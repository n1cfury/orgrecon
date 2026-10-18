"""Indicative regulatory frameworks from industry/type keywords. Offline.

This is a heuristic screen for recon, not a legal determination. Rules are
data: add a dict to RULES to extend. Matching is case-insensitive, on word
boundaries, against the company's industry, instance-of, and description.
"""
from __future__ import annotations

import re
from typing import Any

RULES: list[dict[str, Any]] = [
    {"name": "HIPAA", "full": "Health Insurance Portability and Accountability Act",
     "keywords": ["health care", "healthcare", "hospital", "health insurance", "clinic",
                  "health maintenance organization", "managed care", "telehealth",
                  "health services", "health system", "pharmacy"]},
    {"name": "FDA 21 CFR", "full": "FDA regulations (Part 820 QMSR, Part 11 e-records)",
     "keywords": ["medical device", "medical equipment", "medical technology",
                  "pharmaceutical", "biotechnology", "biopharmaceutical", "drug"]},
    {"name": "FERPA", "full": "Family Educational Rights and Privacy Act",
     "keywords": ["education", "educational", "university", "college", "school",
                  "e-learning", "edtech"]},
    {"name": "GLBA", "full": "Gramm-Leach-Bliley Act",
     "keywords": ["bank", "banking", "financial services", "insurance", "credit",
                  "lending", "mortgage", "investment", "asset management", "brokerage",
                  "fintech", "financial technology", "payment", "credit card"]},
    {"name": "PCI DSS", "full": "Payment Card Industry Data Security Standard (industry standard)",
     "keywords": ["retail", "e-commerce", "online shopping", "payment", "credit card",
                  "hospitality", "restaurant", "hotel", "airline"]},
    {"name": "NERC CIP", "full": "NERC Critical Infrastructure Protection",
     "keywords": ["electric utility", "electricity", "electric power", "power generation",
                  "utility", "energy industry"]},
    {"name": "CMMC / DFARS", "full": "DoD Cybersecurity Maturity Model Certification",
     "keywords": ["defense", "defence", "arms industry", "aerospace", "defense contractor",
                  "military"]},
]

US_EXCHANGE = re.compile(r"nasdaq|new york stock exchange|\bnyse\b|cboe", re.I)


def _rx(keyword: str) -> re.Pattern:
    return re.compile(r"(?<![a-z])" + re.escape(keyword) + r"(?![a-z])", re.I)


_COMPILED = [(r, [(k, _rx(k)) for k in r["keywords"]]) for r in RULES]


def assess(texts: list[str], *, public: bool, exchanges: list[str],
           sec_filer: bool) -> list[dict[str, str]]:
    haystack = [t for t in texts if t]
    out = []
    for rule, patterns in _COMPILED:
        for kw, rx in patterns:
            hit = next((t for t in haystack if rx.search(t)), None)
            if hit:
                out.append({"name": rule["name"], "full": rule["full"],
                            "reason": f"Industry/type: {hit}"})
                break
    if public and (sec_filer or any(US_EXCHANGE.search(e) for e in exchanges)):
        out.append({"name": "SOX", "full": "Sarbanes-Oxley Act",
                    "reason": "Publicly traded, SEC registrant" if sec_filer
                    else "Listed on a US exchange"})
    return out


SIZE_BANDS = [(10_000, "Enterprise"), (1_000, "Large"), (50, "Mid-size"), (1, "Small")]


def size_band(employees: int | None) -> str | None:
    if not employees or employees < 1:
        return None
    return next(label for floor, label in SIZE_BANDS if employees >= floor)
