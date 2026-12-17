"""Keep the identity of verified, byte-equivalent lexical compilers."""


# The short-span cache only reuses an existing tokenizer result. Preserve
# retries and rollback to 1d0ed49 for these exact builds. Each key covers the
# compiler sources, dictionary and effective tokenizer versions. Any future
# change gets its own identity unless separately verified for compatibility.
_EQUIVALENT_COMPILERS: dict[str, str] = {
    # BlingFire
    "8f94f5ec7b34cd1fbb9e41e9a4cb994e33584ddd27bb608777625425f67c21d1":
        "0ad9b5eaf40bfd7df13fa0920ae4f4c6c266a75e489cf2b53ed0c4176cb35420",
    # Syntok fallback
    "16e9df4b7719635919231beb6c8693ad9e1ef04808a182589bf4c8b0fcbbc3cd":
        "213b58eee4596f6e760fc61c1f6dfb220105e99d5fb5c3729e0a0b76b809c6bb",
}


def resolveCompilerIdentity(fingerprint: str) -> str:
    return _EQUIVALENT_COMPILERS.get(fingerprint, fingerprint)
