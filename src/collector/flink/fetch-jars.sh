#!/bin/sh
set -eu

fetch() {
    name=$1
    expected=$2
    artifact=$3
    dest="/flink-libs/$name.jar"
    for central in https://repo.maven.apache.org/maven2 https://maven-central.storage-download.googleapis.com/maven2; do
        if curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
               --retry 2 --retry-all-errors --retry-max-time 25 --connect-timeout 8 --max-time 90 \
               --output "$dest.part" "$central/$artifact" &&
           printf '%s  %s\n' "$expected" "$dest.part" | sha256sum --check --status; then
            chmod 0644 "$dest.part"
            mv "$dest.part" "$dest"
            return 0
        fi
        echo "Could not verify $name from $central" >&2
    done
    echo "No source returned the pinned SHA-256 for $name" >&2
    return 1
}

fetch jakarta-mail f48001755a4a591bb1b602965337fcf316d794c43783052f88ede05130539358 \
    org/eclipse/angus/jakarta.mail/2.0.5/jakarta.mail-2.0.5.jar
fetch jakarta-activation c9db52100ce6c8aac95cc39075f95720d2e561b11f8051b81c121ad4effd7004 \
    jakarta/activation/jakarta.activation-api/2.1.4/jakarta.activation-api-2.1.4.jar
fetch flink-sql-connector-kafka 11cbbcd1163c4fae0d23f9e2c55b4ff57a719a39fe96fc780001cd21a4e5ba15 \
    org/apache/flink/flink-sql-connector-kafka/5.0.0-2.1/flink-sql-connector-kafka-5.0.0-2.1.jar
fetch postgresql 69020b3bd20984543e817393f2e6c01a890ef2e37a77dd11d6d8508181d079ab \
    org/postgresql/postgresql/42.7.5/postgresql-42.7.5.jar
