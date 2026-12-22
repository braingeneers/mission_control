"""Verify committed generation coverage and preserve new source generations."""

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
from functools import partial
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid5

from botocore.exceptions import BotoCoreError, ClientError

from archive_audit import audit_result, parse_head
from archive_generation_coverage import CoverageRecord, iter_committed_generations
from archive_generations import (
    Generation, IncompleteCapture, MAX_RECEIPT_BYTES, VerificationError, call_once, encode, head,
    put_ceph_document, put_generation, read_recovery_catalog, require, seal_recovery_batch, sha256, verify_archive,
)
from lifecycle_controls import is_lifecycle_control_key, is_retention_marker
from source_generation_plan import file_sha256, load_generation_plan, open_source_identities
from stage4_keys import UNSAFE_KEY, normalize_bucket_object_key


CAPTURE_ERRORS = (BotoCoreError, ClientError, OSError, VerificationError)
BATCH_OBJECTS = 128
BATCH_BYTES = 8 * 2**30
COVERAGE_FIELDS = ('bucket_key', 'source_size', 'source_last_modified', 'source_etag', 'source_version_id',
                   'source_generation', 'archive_key', 'full_sha256', 'checksum_sha256', 'checksum_type',
                   'batch_id', 'receipt_sha256')


def validate_generation_plan(path, summary, put_keys, candidates, *, exclusions, source_prefixes, repairs=()):
    evidence = summary.get('generation_plan')
    require(isinstance(evidence, dict) and evidence.get('sha256') == file_sha256(Path(path)),
            'Generation plan SHA-256 disagrees with the comparison')
    plan = load_generation_plan(path)
    require(type(evidence.get('rows')) is int and evidence['rows'] == len(plan)
            and type(evidence.get('bytes')) is int
            and evidence['bytes'] == sum(item.size for _, item in plan.values()),
            'Generation plan counts disagree with the comparison')
    require(plan.keys() <= put_keys | candidates, 'A planned generation is outside the validated backup plan')
    require(all(key.startswith(source_prefixes) and normalize_bucket_object_key(key) == key
                and not UNSAFE_KEY.search(key) and not is_lifecycle_control_key(key)
                and not exclusions.matches(key) for key in plan),
            'Generation plan contains a key outside the configured source roots or an unsafe, control or excluded key')
    actual_repairs = {item for change, item in plan.values() if change == 'repair'}
    require(actual_repairs == set(repairs), 'Generation plan differs from the independently reviewed repair manifest')
    return plan


def check_source_projection(path, expected_digest, repairs):
    require(file_sha256(Path(path)) == expected_digest, 'Current source identity snapshot differs from the comparison')
    expected = {item.key: item for item in repairs}
    blocked = {}
    if not expected:
        return blocked
    with open_source_identities(path) as observed:
        for item in observed:
            approved = expected.pop(item.key, None)
            if approved is not None and approved != item:
                blocked[item.key] = audit_result('source_changed', {
                    'size': item.size, 'modified': datetime.fromisoformat(item.last_modified),
                })
    blocked.update({key: audit_result('source_missing') for key in expected})
    return blocked


def collect_proofs(records, wanted):
    proofs = {}
    for record in records:
        key = record.generation.source_key
        if key not in wanted:
            continue
        identity = record.generation
        data_proof = (record.archive_key, record.full_sha256, record.checksum_sha256, record.checksum_type)
        previous = proofs.setdefault(key, {}).setdefault(identity, record)
        require(data_proof == (previous.archive_key, previous.full_sha256,
                               previous.checksum_sha256, previous.checksum_type),
                'Conflicting committed proofs for one source generation')
    return proofs


def failure_summary(error):
    if isinstance(error, VerificationError):
        return str(error)
    if isinstance(error, ClientError):
        return f"{error.operation_name} returned {error.response.get('Error', {}).get('Code', 'unknown')}"
    return type(error).__name__


def transfer_batches(entries):
    batch = []
    total = 0
    for item in entries:
        generation = item[0]
        if batch and (len(batch) >= BATCH_OBJECTS or total + generation.size > BATCH_BYTES):
            yield batch
            batch, total = [], 0
        batch.append(item)
        total += generation.size
    if batch:
        yield batch


class GenerationProtection:
    def __init__(self, source, archive, *, archive_bucket, catalog_bucket, run_id, wanted, retry=call_once, stats=None):
        self.source = source
        self.archive = archive
        self.archive_bucket = archive_bucket
        self.catalog_bucket = catalog_bucket
        self.run_id = UUID(run_id)
        self.retry = retry
        self.stats = stats
        self.verified = {}
        self.proofs = collect_proofs(iter_committed_generations(
            archive, source, archive_bucket=archive_bucket, catalog_bucket=catalog_bucket,
            on_missing_live_receipt=self.recover_live_receipt,
        ), wanted)

    def recover_live_receipt(self, location, payload, plan_digest):
        self.retry(put_ceph_document, self.source, location, payload,
                   plan_digest=plan_digest, max_bytes=MAX_RECEIPT_BYTES)

    def source_observation(self, source_key):
        bucket, _, key = source_key.partition('/')
        try:
            response = self.retry(self.source.head_object, Bucket=bucket, Key=key)
        except ClientError as error:
            status = error.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
            return None, None, 'source_missing' if status == 404 else 'source_unreadable'
        except (BotoCoreError, OSError):
            return None, None, 'source_unreadable'
        state, metadata = parse_head(response)
        if state != 'present':
            return None, metadata, f'source_{state}'
        try:
            return Generation.observed(source_key, response), metadata, None
        except VerificationError:
            return None, metadata, 'source_unreadable'

    def archived_proof(self, generation, metadata):
        self.verified.pop(generation.source_key, None)
        proof = self.proofs.get(generation.source_key, {}).get(generation)
        if proof is None:
            return None

        archived = None
        try:
            response = self.retry(head, self.archive, {'Bucket': self.archive_bucket, 'Key': proof.archive_key})
            if response is None:
                return audit_result('archive_missing', metadata)
            _, archived = parse_head(response)
            verify_archive(response, generation.size, proof.checksum_sha256, proof.checksum_type, generation.identity)
        except (BotoCoreError, ClientError, VerificationError):
            return audit_result('archive_unreadable', metadata, archived)

        observed, current_metadata, reason = self.source_observation(generation.source_key)
        if reason == 'source_unreadable':
            return audit_result(reason, current_metadata or metadata, archived)
        if observed != generation:
            return audit_result('source_changed', current_metadata or metadata, archived)
        self.verified[generation.source_key] = proof
        return audit_result(source=metadata, archive=archived)

    def audit(self, source_key):
        self.verified.pop(source_key, None)
        if source_key not in self.proofs:
            return None
        generation, metadata, reason = self.source_observation(source_key)
        if reason:
            return audit_result(reason, metadata)
        return self.archived_proof(generation, metadata) or audit_result('source_changed', metadata)

    def prefer_canonical(self, generation, can_create):
        previous = self.retry(head, self.archive, {'Bucket': self.archive_bucket, 'Key': generation.source_key})
        if previous is None:
            return can_create
        return previous.get('Metadata', {}).get('source-generation') == generation.identity

    def capture(self, online, archive, bucket, archive_key, generation, part_size, storage_class):
        identity = generation.identity
        options = {}
        if self.stats is not None:
            self.stats.record_transfer_start(identity)
            options['on_bytes'] = partial(self.stats.record_transfer_progress, identity)
        try:
            return self.retry(
                put_generation, online, archive, bucket, archive_key, generation, part_size, storage_class, **options,
            )
        except CAPTURE_ERRORS as error:
            print(f'Generation {identity} could not be captured: {failure_summary(error)}', flush=True)
            return None
        finally:
            if self.stats is not None:
                self.stats.record_transfer_end(identity)

    def seal_batch(self, batch, capture):
        generations = [generation for generation, _, _ in batch]
        canonical = [generation.source_key for generation, _, use_canonical in batch if use_canonical]
        batch_scope = sha256(encode({'generations': [generation.identity for generation in generations],
                                     'canonical': canonical}))
        batch_id = str(uuid5(self.run_id, batch_scope))
        try:
            receipt = seal_recovery_batch(
                self.source, self.archive, self.source,
                archive_bucket=self.archive_bucket, catalog_bucket=self.catalog_bucket,
                batch_id=batch_id, generations=generations, canonical_source_keys=canonical,
                max_objects=len(batch), max_bytes=sum(item.size for item in generations),
                capture=capture, retry=self.retry,
            )
            entries = self.retry(
                read_recovery_catalog,
                self.archive, self.source, archive_bucket=self.archive_bucket, catalog_bucket=self.catalog_bucket,
                batch_id=batch_id, receipt_sha256=receipt['sha256'],
            )
        except IncompleteCapture:
            raise
        except CAPTURE_ERRORS as error:
            print(f'Generation batch {batch_id} could not commit: {failure_summary(error)}', flush=True)
            return {item.source_key: audit_result('upload_failed', metadata) for item, metadata, _ in batch}

        results = {}
        for item, metadata, _ in batch:
            generation, entry = entries[item.source_key]
            require(generation == item, 'Published generation differs from the captured source')
            proof = CoverageRecord(
                batch_id, receipt['sha256'], generation, entry['archive_key'], entry['full_sha256'],
                entry['checksum_sha256'], entry['checksum_type'],
            )
            self.proofs.setdefault(item.source_key, {})[item] = proof
            observed, current, reason = self.source_observation(item.source_key)
            if observed != item:
                reason = reason if reason == 'source_unreadable' else 'source_changed'
            else:
                self.verified[item.source_key] = proof
            results[item.source_key] = audit_result(reason, current or metadata)
        return results

    def capture_batch(self, batch):
        try:
            return self.seal_batch(batch, self.capture)
        except IncompleteCapture as incomplete:
            captured = incomplete.captured

        # Reuse only the verified results of this attempt. Reopening a source
        # here could lose an earlier version that changed after capture.
        def reuse(online, archive, bucket, archive_key, generation, part_size, storage_class):
            return captured[generation]

        subset = [candidate for candidate in batch if candidate[0] in captured]
        results = self.seal_batch(subset, reuse) if subset else {}
        for item, metadata, _ in batch:
            if item not in captured:
                observed, current, reason = self.source_observation(item.source_key)
                reason = reason or ('source_changed' if observed != item else 'upload_failed')
                results[item.source_key] = audit_result(reason, current or metadata)
        return results

    def preflight(self, planned, *, put_keys):
        source_key, (change, expected) = planned
        self.verified.pop(source_key, None)
        generation, metadata, reason = self.source_observation(source_key)
        if reason:
            return audit_result(reason, metadata), None
        if not expected.matches_generation(generation):
            return audit_result('source_changed', metadata), None
        existing = self.archived_proof(generation, metadata)
        if existing is not None:
            return existing, None
        try:
            canonical = change == 'new' and self.prefer_canonical(generation, source_key in put_keys)
        except (BotoCoreError, ClientError):
            return audit_result('archive_unreadable', metadata), None
        return None, (generation, metadata, canonical)

    def protect(self, plan, put_keys, workers, *, eligible_count, max_upload_fraction, blocked=None,
                max_pending_tasks=None):
        pending_limit = workers if max_pending_tasks is None else max_pending_tasks
        require(pending_limit >= 1, 'Generation preflight requires a positive pending-task limit')
        results = dict(blocked or {})
        for source_key in results:
            self.verified.pop(source_key, None)
        pending = []
        candidates = ((key, item) for key, item in plan.items() if key not in results)
        check = partial(self.preflight, put_keys=put_keys)
        checked = len(results)
        next_report = 1000
        # Consume each bounded batch in plan order, even when the HEADs
        # complete out of order, so deterministic upload batches are preserved.
        with ThreadPoolExecutor(max_workers=workers) as executor:
            while batch := list(islice(candidates, pending_limit)):
                for (source_key, _), (outcome, candidate) in zip(batch, executor.map(check, batch)):
                    if outcome is not None:
                        results[source_key] = outcome
                    else:
                        pending.append(candidate)
                checked += len(batch)
                if checked >= next_report:
                    print(f'Generation preflight: {checked}/{len(plan)} checked, '
                          f'{len(pending)} pending captures', flush=True)
                    next_report = (checked // 1000 + 1) * 1000
        require(checked == len(plan), 'Generation preflight did not account for the complete plan')
        print(f'Generation preflight complete: {checked}/{len(plan)} checked, '
              f'{len(pending)} pending captures', flush=True)
        scientific_puts = {key for key in put_keys if key not in self.verified and not is_retention_marker(key)}
        required_writes = scientific_puts | {generation.source_key for generation, _, _ in pending}
        if len(required_writes) > len(scientific_puts):
            require(eligible_count > 0 and len(required_writes) / eligible_count <= max_upload_fraction,
                    'Combined backup and generation plan exceeds the upload-fraction guard')
        if self.stats is not None:
            for outcome in results.values():
                self.stats.record_completion(outcome['reason'] is None, 0)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for result in executor.map(self.capture_batch, transfer_batches(pending)):
                results.update(result)
                if self.stats is not None:
                    for key, outcome in result.items():
                        self.stats.record_completion(outcome['reason'] is None, plan[key][1].size)
        require(results.keys() == plan.keys(), 'Generation protection did not account for the complete plan')
        return results

    def write_coverage(self, path):
        with open(path, 'w', encoding='utf-8', newline='') as output:
            writer = csv.writer(output, lineterminator='\n')
            writer.writerow(COVERAGE_FIELDS)
            for key, proof in sorted(self.verified.items()):
                generation = proof.generation
                writer.writerow((key, generation.size, generation.last_modified, generation.etag,
                                 generation.version_id, generation.identity, proof.archive_key, proof.full_sha256,
                                 proof.checksum_sha256, proof.checksum_type, proof.batch_id, proof.receipt_sha256))
        return {'rows': len(self.verified), 'sha256': file_sha256(Path(path))}
