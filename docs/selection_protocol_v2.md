# Selection Protocol Version 2

## Receiver contract

The receiver may possess only:

- a high-entropy channel key;
- the immutable codebook corpus and manifest ID;
- channel and message identifiers;
- ordered public slot contexts; and
- bodies independently observed in those slots.

It may not receive the replaced body, plaintext, plaintext length, derived
nonce, selected indices, body hashes, encoder report, or payload markers.

## Framing and synchronization

The authenticated frame is:

```text
DPS2 | version | four-byte payload length | encrypted payload | 16-byte HMAC tag
```

The session nonce, encryption key, authentication key, and keyed candidate
ordering are derived with domain-separated HMAC-SHA256 from the channel key and
canonical public session state. Message length is recovered from the frame.

Hard-negative retrieval uses only the public slot anchor. Payload-bearing text
is excluded from the anchor. When only an artifact identifier or URL is
available, the generation report records that weaker anchor source.

This is an implemented authenticated protocol, not a formally proven
steganographic construction. The paper must not claim cryptographic
indistinguishability from these implementation choices alone.
