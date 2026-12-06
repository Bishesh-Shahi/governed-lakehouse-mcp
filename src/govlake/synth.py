"""Seeded synthetic data in Synthea's CSV schema (lower-cased column names).

This keeps tests and CI hermetic. Real Synthea output uses the same column names, so it loads
through the same path. One addition: `patients.organization` is the organization the patient is
attributed to (Synthea implies it through encounters); row-level rules filter on it.

Every value is fabricated: SSNs use the never-issued 999 area number (as Synthea does), and
organizations, people and addresses are invented.
"""

from __future__ import annotations

import random
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pyarrow as pa

WINDOW_START = datetime(2024, 1, 1)
WINDOW_DAYS = 731  # 2024-01-01 .. 2025-12-31

ORGANIZATIONS = ["org-northside", "org-riverbend", "org-lakeview", "org-hillcrest"]
PAYERS: list[tuple[str, float, Decimal]] = [  # name, share of patients, coverage rate
    ("Medicare", 0.30, Decimal("0.80")),
    ("Medicaid", 0.20, Decimal("0.90")),
    ("Commercial Plan A", 0.35, Decimal("0.70")),
    ("NO_INSURANCE", 0.15, Decimal("0.00")),
]
# class, weight, typical minutes, base cost, SNOMED code, description
ENCOUNTER_CLASSES: list[tuple[str, float, int, int, str, str]] = [
    ("wellness", 0.30, 30, 136, "410620009", "Well child visit (procedure)"),
    ("ambulatory", 0.35, 25, 129, "185345009", "Encounter for symptom (procedure)"),
    ("outpatient", 0.15, 60, 210, "185349003", "Encounter for check up (procedure)"),
    ("urgentcare", 0.08, 45, 150, "702927004", "Urgent care clinic (environment)"),
    ("emergency", 0.08, 180, 980, "50849002", "Emergency room admission (procedure)"),
    ("inpatient", 0.04, 4320, 4200, "32485007", "Hospital admission (procedure)"),
]
FIRST = ["Avery", "Jordan", "Riley", "Morgan", "Quinn", "Casey", "Rowan", "Sage", "Emery", "Kai"]
LAST = ["Okafor", "Lindqvist", "Moreau", "Tanaka", "Haddad", "Novak", "Reyes", "Byrne", "Iyer"]
STREETS = ["Maple", "Cedar", "Harbor", "Mill", "Orchard", "Granite", "Willow", "Summit"]
CITIES = ["Boston", "Worcester", "Springfield", "Lowell", "Cambridge"]

PATIENTS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("birthdate", pa.date32()),
        ("ssn", pa.string()),
        ("first", pa.string()),
        ("last", pa.string()),
        ("gender", pa.string()),
        ("address", pa.string()),
        ("city", pa.string()),
        ("state", pa.string()),
        ("zip", pa.string()),
        ("organization", pa.string()),
    ]
)
ENCOUNTERS_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("start", pa.timestamp("us")),
        ("stop", pa.timestamp("us")),
        ("patient", pa.string()),
        ("organization", pa.string()),
        ("payer", pa.string()),
        ("encounterclass", pa.string()),
        ("code", pa.string()),
        ("description", pa.string()),
        ("base_encounter_cost", pa.decimal128(12, 2)),
        ("total_claim_cost", pa.decimal128(12, 2)),
        ("payer_coverage", pa.decimal128(12, 2)),
    ]
)


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _money(value: float) -> Decimal:
    return Decimal(str(round(value, 2))).quantize(Decimal("0.01"))


def generate(n_patients: int = 500, seed: int = 42) -> dict[str, pa.Table]:
    """Return {"patients": ..., "encounters": ...}; identical output for identical arguments."""
    rng = random.Random(seed)  # noqa: S311 - synthetic data, not cryptography
    patients: list[dict[str, object]] = []
    encounters: list[dict[str, object]] = []
    payer_names = [p[0] for p in PAYERS]
    payer_weights = [p[1] for p in PAYERS]
    coverage = {p[0]: p[2] for p in PAYERS}
    class_weights = [c[1] for c in ENCOUNTER_CLASSES]

    for _ in range(n_patients):
        pid = _uuid(rng)
        org = rng.choice(ORGANIZATIONS)
        payer = rng.choices(payer_names, payer_weights)[0]
        patients.append(
            {
                "id": pid,
                "birthdate": date(1940, 1, 1) + timedelta(days=rng.randrange(84 * 365)),
                "ssn": f"999-{rng.randrange(10, 100)}-{rng.randrange(1000, 10000)}",
                "first": rng.choice(FIRST),
                "last": rng.choice(LAST),
                "gender": rng.choice("MF"),
                "address": f"{rng.randrange(1, 9999)} {rng.choice(STREETS)} Street",
                "city": rng.choice(CITIES),
                "state": "Massachusetts",
                "zip": f"02{rng.randrange(100, 1000)}",
                "organization": org,
            }
        )
        for _ in range(rng.randint(1, 12)):
            cls, _w, minutes, base, code, desc = rng.choices(ENCOUNTER_CLASSES, class_weights)[0]
            start = WINDOW_START + timedelta(seconds=rng.randrange(WINDOW_DAYS * 86_400))
            base_cost = _money(base * rng.uniform(0.8, 1.2))
            total = _money(float(base_cost) * rng.uniform(1.0, 3.0))
            encounters.append(
                {
                    "id": _uuid(rng),
                    "start": start,
                    "stop": start + timedelta(minutes=minutes),
                    "patient": pid,
                    "organization": org if rng.random() < 0.9 else rng.choice(ORGANIZATIONS),
                    "payer": payer,
                    "encounterclass": cls,
                    "code": code,
                    "description": desc,
                    "base_encounter_cost": base_cost,
                    "total_claim_cost": total,
                    "payer_coverage": (total * coverage[payer]).quantize(Decimal("0.01")),
                }
            )

    return {
        "patients": pa.Table.from_pylist(patients, schema=PATIENTS_SCHEMA),
        "encounters": pa.Table.from_pylist(encounters, schema=ENCOUNTERS_SCHEMA),
    }
