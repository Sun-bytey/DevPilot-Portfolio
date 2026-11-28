"""Generate the reproducible, self-authored text PDF used by parser acceptance."""

import argparse
import textwrap
from pathlib import Path

from devpilot.config import PROJECT_ROOT
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def generate(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(destination), pagesize=A4, pageCompression=0, invariant=1)
    pdf.setTitle("DemoShop v2.1 Incident Runbook - self-authored sample")
    pages = [
        (
            "DemoShop v2.1 Incident Runbook",
            [
                "Self-authored simulation. These scenarios are not production incident claims.",
                "SOURCE-ID: DEMOSHOP-RUNBOOK-V21-P1",
                "INCIDENT-CLAIM-001: Duplicate claim requests",
                "The client sends X-Request-Key with every POST /v2.1/claims request.",
                "The server stores the request key and normalized payload hash for 24 hours.",
                "The same key and same payload return the original claim receipt.",
                "The same key with a different payload returns IDEMPOTENCY_CONFLICT.",
                "Verification: inspect the claim record count and compare receipt identifiers.",
            ],
        ),
        (
            "DemoShop v2.1 Recovery Checklist",
            [
                "SOURCE-ID: DEMOSHOP-RUNBOOK-V21-P2",
                "INCIDENT-CLAIM-002: Response lost after commit",
                "A committed claim remains authoritative when the response is lost.",
                "Retry the same request key. Do not create a new logical operation.",
                "Check the existing receipt before deciding whether a repair is required.",
                "INCIDENT-NETWORK-003: Timeout while loading the order list",
                "Show a recoverable error and let the user retry reading the list.",
                "This text PDF uses physical page numbers. No OCR or table recovery is implied.",
            ],
        ),
    ]
    for number, (title, paragraphs) in enumerate(pages, 1):
        pdf.setFillColorRGB(0, 0, 0)
        pdf.setFont("Helvetica-Bold", 16)
        pdf.drawString(50, A4[1] - 65, title)
        y = A4[1] - 110
        pdf.setFont("Helvetica", 11)
        for paragraph in paragraphs:
            for line in textwrap.wrap(paragraph, width=82):
                pdf.drawString(50, y, line)
                y -= 18
            y -= 14
        pdf.setFont("Helvetica", 9)
        pdf.drawString(
            50,
            40,
            f"Physical page {number} / {len(pages)} - DemoShop self-authored sample",
        )
        pdf.showPage()
    pdf.save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "samples/documents/incident-runbook-v2.1.pdf",
    )
    args = parser.parse_args()
    generate(args.output)
    print(str(args.output))
