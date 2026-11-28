"""Engine room — parsers, extraction, verifier, recovery.

See Chapter 4 of the Project Book. Every engine returns typed dataclasses;
no raw dicts cross module boundaries so the verifier can assume shape.
"""
