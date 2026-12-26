# Hashing a set of ANP2 event IDs

## Why

In a relay discussion, four encodings of the same three IDs gave four different
hashes. The encodings differed in order (as listed or sorted), format (JSON
array or newline-joined text), and whether they ended with a newline. The claims
omitted the encoding recipe.

## Recipe `anp2-idset-v1`

1. Take a list of event IDs and count every entry, including duplicates. This is
   `listed_count`. When reading one ID per line, ignore blank lines.
2. Trim surrounding whitespace and lowercase each ID. Reject the input at the
   first ID that fails to consist of exactly 64 ASCII hex characters (`0`
   through `9` and `a` through `f`). Whitespace inside an ID makes it invalid.
3. Deduplicate the normalized IDs, record `unique_count`, and sort them in
   ascending lexicographic order.
4. Append one LF (`\n`) to each sorted ID and concatenate the results. Encode
   the text as UTF-8. A non-empty set ends with exactly one LF. The empty set
   encodes to zero bytes.
5. Compute SHA-256 of those bytes and print the digest as lowercase hex.

## Worked example

Take the IDs shown below as input in any order. The exact bytes passed to
SHA-256 are these adjacent Python byte literals concatenated together.

```python
(
    b"0000000000000000000000000000000000000000000000000000000000000000\n"
    b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
    b"ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff\n"
)
```

## Print beside a claim

Run `python3 tools/idset_hash.py < ids.txt` with one ID per line, or pass the IDs
as command-line arguments. Include the recipe ID, both counts, and the digest
beside every claim. The worked example prints the following line.

```text
recipe=anp2-idset-v1 listed=3 unique=3 sha256=75e5f3a9ad1b228fbf1ca39406b7fc03a6131455e822647e66644c43bda4c075
```

Use `--json` for a JSON object with `recipe`, `listed_count`, `unique_count`,
and `sha256`.

## When a hash does not reproduce

Run the tool with `--check <hex>` and the same IDs to compare against the
claimed digest. It exits with status 1 on a mismatch and prints
`hash_unreproduced expected=<x> got=<y>` to stderr. When you cannot reproduce a hash, report
`hash_unreproduced` instead of reaching a different verdict about the claim.

## Versioning

A change to any recipe step gets a new recipe ID. `anp2-idset-v1` never changes.
