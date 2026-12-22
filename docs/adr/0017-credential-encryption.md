# 0017: Provider credentials are encrypted with a key per credential

Status: accepted, 2026-12-22

## Context

The gateway holds every provider key of the company. A copy of the database, a backup or a log of queries must not be enough to use them. The data plane needs the keys in plain text to call providers, but it may not import the database layer ([ADR 0002](0002-package-graph.md)).

## Decision

- **Envelope encryption.** Each credential has its own random 256-bit data key. The secret is encrypted with it using AES-256-GCM, and the data key is encrypted ("wrapped") with a key-encryption key that is never stored in Postgres.
- **The key-encryption key** comes from an environment variable or a file: 32 random bytes in base64. Several keys can be given, newest first. The newest wraps new data keys, and the older ones can still unwrap, so the key can be replaced without downtime. Each key is known by an id derived from the key with HMAC-SHA256, which says nothing about the key itself.
- **What is stored**: the ciphertext, the wrapped data key, and the id of the key-encryption key. Each ciphertext starts with a format version byte and its own random 96-bit nonce.
- **Bound to its row.** The organisation id and the credential id are authenticated data for both encryptions. A ciphertext copied to another credential or another organisation does not decrypt. This is why ids are made before the row is written ([ADR 0016](0016-store-and-tenancy.md)).
- **Replacing the key-encryption key** re-wraps the data keys only. The secrets themselves are not decrypted.
- **It lives in `tallygate.config.crypto`**, which both planes may import. The control plane encrypts, and the data plane decrypts the credentials in a snapshot when it loads it.
- **Errors say nothing about keys.** A failure says which credential could not be decrypted and whether its key-encryption key is unknown or the data does not match. It never includes key material, plaintext or ciphertext. Decrypted secrets are pydantic `SecretStr`, which hides them when printed.

## Consequences

- Somebody with the database and not the key-encryption key learns which credentials exist, but not their values.
- Somebody with both has everything. Keeping the key in a cloud key management service is planned after the first release, behind the same interface.
- Losing every copy of the key-encryption key loses every credential. Operators have to keep it as safely as the provider keys themselves.
- Nonces are random. AES-GCM allows about four billion encryptions with one key before random nonces risk repeating. Each data key encrypts one secret, and each key-encryption key wraps one data key per credential change, far below that.
