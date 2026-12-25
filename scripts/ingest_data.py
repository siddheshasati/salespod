from __future__ import annotations

import argparse
from pathlib import Path

from salespod.application.ingestion_service import IngestionService
from salespod.config import Settings
from salespod.infrastructure.db.session import create_schema, create_session_factory


def main() -> None:
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(
        description="Ingest realistic CRM CSV/JSON or call transcripts (.txt/.vtt) into Sales Pod"
    )
    parser.add_argument("path", help="Path to CSV, JSON, or transcript (.txt/.vtt) file")
    parser.add_argument(
        "--kind",
        choices=["auto", "csv", "json", "transcript"],
        default="auto",
        help="Input format (defaults to extension-based detection)",
    )
    parser.add_argument("--company", help="Target company name/domain (for transcripts)")
    parser.add_argument("--deal", help="Target deal name/ID (for transcripts)")
    parser.add_argument("--email", help="Lead email (for transcripts)")
    parser.add_argument("--actor", default="cli_ingest")
    args = parser.parse_args()

    file_path = Path(args.path)
    if not file_path.exists():
        raise SystemExit(f"File not found: {file_path}")

    settings.ensure_database_parent()
    create_schema(settings.database_url)
    service = IngestionService(create_session_factory(settings.database_url))
    content = file_path.read_text(encoding="utf-8-sig")

    kind = args.kind
    if kind == "auto":
        ext = file_path.suffix.lower()
        if ext == ".csv":
            kind = "csv"
        elif ext == ".json":
            kind = "json"
        else:
            kind = "transcript"

    if kind == "csv":
        res = service.ingest_crm_csv(content, actor=args.actor, source_name=file_path.name)
        print(
            f"Ingested CSV ({file_path.name}): rows={res.rows_processed}, skipped={res.rows_skipped}, "
            f"companies=+{res.companies_created}, leads=+{res.leads_created}, deals=+{res.deals_created}, "
            f"pii_redacted={res.pii_redactions}, injection_flags={res.injection_flags}"
        )
    elif kind == "json":
        res = service.ingest_crm_json(content, actor=args.actor, source_name=file_path.name)
        print(
            f"Ingested JSON ({file_path.name}): rows={res.rows_processed}, skipped={res.rows_skipped}, "
            f"companies=+{res.companies_created}, leads=+{res.leads_created}, deals=+{res.deals_created}, "
            f"pii_redacted={res.pii_redactions}, injection_flags={res.injection_flags}"
        )
    else:
        res = service.ingest_transcript(
            content,
            company_query=args.company,
            deal_query=args.deal,
            lead_email=args.email,
            actor=args.actor,
        )
        print(
            f"Ingested transcript {res.transcript_id} for {res.company_name}: "
            f"pii_redacted={res.pii_redactions}, injection_suspicious={res.injection_suspicious}"
        )


if __name__ == "__main__":
    main()
