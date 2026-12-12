#!/usr/bin/env bash
set -euo pipefail

#
# This script is used to run the data lifecycle process,
# backing up data from NRP/S3 to AWS/Glacier and deleting expired data.
# See mission_control/data-lifecycle/README.md for more information.
#

#####################################################################################
## Stage 1:
## Copy data-lifecycle.yaml file and latest AWS inventory file (both locally and to NRP/S3)
#####################################################################################

echo "#"
echo "# Stage 1: Prepare inventory files."
echo "#"
echo "Current date/time (UTC):" $(date -u +"%Y-%m-%dT%H:%M:%SZ")

glacier_profile_args=()
if [ -n "${GLACIER_PROFILE:-}" ]; then
  glacier_profile_args=(--profile "${GLACIER_PROFILE}")
fi

inventory_prefix=$(printf '%s' "$AWS_INVENTORY_PREFIX" | sed 's#/*$##')
manifest_prefix="$inventory_prefix/$LATEST_INVENTORY_MANIFEST_DATE"
download_dir=$(mktemp -d "$LOCAL_SCRATCH_DIR/glacier-inventory.XXXXXX")
manifest_file="$download_dir/manifest.json"
inventory_file="$LOCAL_SCRATCH_DIR/glacier_inventory.csv.gz"

download_inventory_object() {
  aws --endpoint "$GLACIER_ENDPOINT" "${glacier_profile_args[@]}" s3 cp \
    "s3://$AWS_INVENTORY_BUCKET/$1" "$2" --only-show-errors
}

verify_md5() {
  local expected="$1" path="$2" actual
  actual=$(md5sum < "$path")
  [[ "$expected" =~ ^[[:xdigit:]]{32}$ && "${actual%% *}" == "${expected,,}" ]]
}

download_inventory_object "$manifest_prefix/manifest.json" "$manifest_file"
download_inventory_object "$manifest_prefix/manifest.checksum" "$download_dir/manifest.checksum"
if ! verify_md5 "$(cat "$download_dir/manifest.checksum")" "$manifest_file"; then
  echo 'Glacier inventory manifest checksum did not match.' >&2
  exit 1
fi

if ! jq -e --arg source "$GLACIER_BUCKET" --arg destination "arn:aws:s3:::$AWS_INVENTORY_BUCKET" \
    --arg shard_prefix "$inventory_prefix/data/" '
  .sourceBucket == $source and .destinationBucket == $destination and .fileFormat == "CSV" and
  (.fileSchema | gsub("\\s"; "")) == "Bucket,Key,Size,LastModifiedDate,StorageClass" and
  (.files | type == "array" and length > 0 and
    all(.[]; (.key | type == "string" and startswith($shard_prefix) and test("^[A-Za-z0-9/._-]+$")) and
      (.size | type == "number" and . > 0 and floor == .) and
      (.MD5checksum | type == "string" and test("^[0-9A-Fa-f]{32}$"))) and
    (map(.key) | length == (unique | length)))
' "$manifest_file" >/dev/null; then
  echo 'Glacier inventory manifest has an unexpected schema or shard list.' >&2
  exit 1
fi

shards=$(jq -r '.files[] | [.key, .size, .MD5checksum] | @tsv' "$manifest_file")
while IFS=$'\t' read -r key size checksum; do
  shard_file="$download_dir/shard.csv.gz"
  download_inventory_object "$key" "$shard_file"
  if [[ $(wc -c < "$shard_file") -ne "$size" ]] || ! verify_md5 "$checksum" "$shard_file"; then
    echo "Glacier inventory shard has the wrong length or checksum: $key" >&2
    exit 1
  fi
  gzip -cd "$shard_file"
done <<< "$shards" | gzip -c > "$download_dir/glacier_inventory.csv.gz"
mv "$download_dir/glacier_inventory.csv.gz" "$inventory_file"

echo "Verified Glacier inventory $manifest_prefix and assembled $inventory_file"
aws --endpoint "$NRP_ENDPOINT" s3 cp "$inventory_file" "${PRIMARY_INVENTORY_PATH}glacier_inventory.csv.gz"
gunzip -f "$inventory_file"
