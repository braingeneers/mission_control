"""Verify committed generation coverage and preserve new source generations."""

from concurrent.futures import ThreadPoolExecutor
import csv
from pathlib import Path
from uuid import UUID, uuid5

from botocore.exceptions import BotoCoreError, ClientError

from archive_audit import audit_result, parse_head
from archive_generation_coverage import CoverageRecord, iter_committed_generations
from archive_generations import (
    Generation, VerificationError, encode, head, read_recovery_catalog, require, seal_recovery_batch, sha256, verify_archive,
)
from lifecycle_controls import is_lifecycle_control_key, is_retention_marker
from source_generation_plan import file_sha256, load_generation_plan
from stage4_keys import UNSAFE_KEY, normalize_bucket_object_key


BATCH_OBJECTS = 128
BATCH_BYTES = 8 * 2**30
COVERAGE_FIELDS = ('bucket_key', 'source_size', 'source_last_modified', 'source_etag', 'source_version_id',
                   'source_generation', 'archive_key', 'full_sha256', 'checksum_sha256', 'checksum_type',
                   'batch_id', 'receipt_sha256')


def validate_generation_plan(path, summary, put_keys, candidates, *, exclusions):
    evidence = summary.get('generation_plan')
    require(isinstance(evidence, dict) and evidence.get('sha256') == file_sha256(Path(path)),
            'Generation plan SHA-256 disagrees with the comparison')
    plan = load_generation_plan(path)
    require(type(evidence.get('rows')) is int and evidence['rows'] == len(plan)
            and type(evidence.get('bytes')) is int
            and evidence['bytes'] == sum(item.size for _, item in plan.values()),
            'Generation plan counts disagree with the comparison')
    require(plan.keys() <= put_keys | candidates, 'A planned generation is outside the validated backup plan')
    require(all(normalize_bucket_object_key(key) == key and not UNSAFE_KEY.search(key)
                and not is_lifecycle_control_key(key) and not exclusions.matches(key) for key in plan),
            'Generation plan contains an unsafe, control or excluded key')
    return plan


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
    def __init__(self, source, archive, *, archive_bucket, catalog_bucket, run_id, wanted):
        self.source = source
        self.archive = archive
        self.archive_bucket = archive_bucket
        self.catalog_bucket = catalog_bucket
        self.run_id = UUID(run_id)
        self.verified = {}
        self.proofs = collect_proofs(iter_committed_generations(
            archive, source, archive_bucket=archive_bucket, catalog_bucket=catalog_bucket,
        ), wanted)

    def source_observation(self, source_key):
        bucket, _, key = source_key.partition('/')
        try:
            response = self.source.head_object(Bucket=bucket, Key=key)
        except ClientError as error:
            status = error.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
            return None, None, 'source_missing' if status == 404 else 'source_unreadable'
        except BotoCoreError:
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
            response = head(self.archive, {'Bucket': self.archive_bucket, 'Key': proof.archive_key})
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

    def prefer_canonical(self, generation, eligible):
        if not eligible:
            return False
        previous = head(self.archive, {'Bucket': self.archive_bucket, 'Key': generation.source_key})
        return previous is None or previous.get('Metadata', {}).get('source-generation') == generation.identity

    def capture_batch(self, batch):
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
            )
            entries = read_recovery_catalog(
                self.archive, self.source, archive_bucket=self.archive_bucket, catalog_bucket=self.catalog_bucket,
                batch_id=batch_id, receipt_sha256=receipt['sha256'],
            )
        except (BotoCoreError, ClientError, OSError, VerificationError) as error:
            print(f'Generation batch {batch_id} could not commit: {type(error).__name__}', flush=True)
            return {item.source_key: audit_result('upload_failed', metadata) for item, metadata, _ in batch}
        results = {}
        for item, metadata, _ in batch:
            observed, current, reason = self.source_observation(item.source_key)
            if observed != item:
                reason = reason if reason == 'source_unreadable' else 'source_changed'
            else:
                generation, entry = entries[item.source_key]
                require(generation == item, 'Published generation differs from the captured source')
                proof = CoverageRecord(
                    batch_id, receipt['sha256'], generation, entry['archive_key'], entry['full_sha256'],
                    entry['checksum_sha256'], entry['checksum_type'],
                )
                self.proofs.setdefault(item.source_key, {})[item] = proof
                self.verified[item.source_key] = proof
            results[item.source_key] = audit_result(reason, current or metadata)
        return results

    def protect(self, plan, put_keys, workers, *, eligible_count, max_upload_fraction):
        results = {}
        pending = []
        for source_key, (change, expected) in plan.items():
            self.verified.pop(source_key, None)
            generation, metadata, reason = self.source_observation(source_key)
            if reason:
                results[source_key] = audit_result(reason, metadata)
                continue
            if not expected.matches_generation(generation):
                results[source_key] = audit_result('source_changed', metadata)
                continue
            existing = self.archived_proof(generation, metadata)
            if existing is not None:
                results[source_key] = existing
                continue
            try:
                canonical = self.prefer_canonical(generation, change == 'new' and source_key in put_keys)
            except (BotoCoreError, ClientError):
                results[source_key] = audit_result('archive_unreadable', metadata)
                continue
            pending.append((generation, metadata, canonical))
        scientific_puts = {key for key in put_keys if key not in self.verified and not is_retention_marker(key)}
        required_writes = scientific_puts | {generation.source_key for generation, _, _ in pending}
        if len(required_writes) > len(scientific_puts):
            require(eligible_count > 0 and len(required_writes) / eligible_count <= max_upload_fraction,
                    'Combined backup and generation plan exceeds the upload-fraction guard')
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for result in executor.map(self.capture_batch, transfer_batches(pending)):
                results.update(result)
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
