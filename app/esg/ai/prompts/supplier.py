"""Prompt that drafts the supplier questionnaire in another language (WS7).
The draft is shown to suppliers marked as machine-translated until a person who
reads the language has checked it. Change the text, change the version."""

from __future__ import annotations

from . import Prompt, obj

TRANSLATE_VERSION = "1"
LANGUAGES = {"hi": "Hindi", "kn": "Kannada", "ta": "Tamil"}

TRANSLATE = Prompt(
    name="supplier.translate", version=TRANSLATE_VERSION, fast=True, max_tokens=8000, effort="low",
    system=(
        "You translate a sustainability questionnaire that an Indian garment company sends to its suppliers: spinning and "
        "fabric mills, dyeing and printing houses, trim and packaging makers. The readers are factory managers and "
        "compliance staff. Write plain, polite, everyday language as used in Indian workplaces, not literary language.\n"
        "Keep these as they are: abbreviations and names such as GHG, Scope 1, Scope 2, tCO2e, LTIFR, ZDHC, MRSL, ETP, CAS, "
        "PPA, BRSR, ISO standard numbers, WRI Aqueduct, SA8000, WRAP, SMETA, amfori BSCI; numbers, units and symbols.\n"
        "Write numbers in the Indian grouping (10,00,000). Translate every item; do not add or drop meaning, do not add notes.\n"
        "Return one item per input key, with the same key."),
    schema=obj({"items": {"type": "array", "items": obj({"key": {"type": "string"}, "text": {"type": "string"}})}}),
)
