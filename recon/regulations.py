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
     "keywords": ["medical device", "medical devices", "medical equipment", "medical technology",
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
    {"name": "ABA Model Rules 1.1 / 1.6(c)",
     "full": "Lawyers' duty of technology competence and reasonable safeguards for client "
             "confidential information (adopted by state bars)",
     "keywords": ["law firm", "legal service", "legal services", "attorney", "attorneys",
                  "law practice", "legal practice"]},
    {"name": "CMMC / DFARS", "full": "DoD Cybersecurity Maturity Model Certification",
     "keywords": ["defense", "defence", "arms industry", "aerospace", "defense contractor",
                  "military"]},
]

# SIC code ranges per rule (inclusive). SIC is the SEC's official industry
# code for every filer, so this is checked before the keyword rules.
SIC_RULES: dict[str, list[tuple[int, int]]] = {
    "HIPAA": [(8000, 8099), (6324, 6324), (5912, 5912)],   # health services, health plans, drug stores
    "FDA 21 CFR": [(2833, 2836), (3841, 3845), (3851, 3851), (5047, 5047), (5122, 5122)],
    "FERPA": [(8200, 8299)],
    "GLBA": [(6000, 6399), (6411, 6411), (6700, 6799)],    # banks, credit, brokers, insurance
    "PCI DSS": [(5200, 5999), (7011, 7011), (4512, 4512), (4724, 4724), (7389, 7389)],
    "NERC CIP": [(4911, 4911), (4931, 4931), (4991, 4991)],
    "ABA Model Rules 1.1 / 1.6(c)": [(8111, 8111)],                # legal services
    "CMMC / DFARS": [(3720, 3729), (3760, 3769), (3795, 3795), (3812, 3812), (3480, 3489)],
}

US_EXCHANGE = re.compile(r"nasdaq|new york stock exchange|\bnyse\b|cboe", re.I)


def _rx(keyword: str) -> re.Pattern:
    return re.compile(r"(?<![a-z])" + re.escape(keyword) + r"(?![a-z])", re.I)


_COMPILED = [(r, [(k, _rx(k)) for k in r["keywords"]]) for r in RULES]


def assess(texts: list[str], *, public: bool, exchanges: list[str],
           sec_filer: bool, sic: dict | None = None) -> list[dict[str, str]]:
    haystack = [t for t in texts if t]
    out = []
    code = int(sic["code"]) if sic and str(sic.get("code", "")).isdigit() else None
    for rule, patterns in _COMPILED:
        if code is not None and any(lo <= code <= hi for lo, hi in SIC_RULES.get(rule["name"], [])):
            label = f"SIC {code}" + (f": {sic['description']}" if sic.get("description") else "")
            out.append({"name": rule["name"], "full": rule["full"], "reason": label})
            continue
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
