\# V-Lens

Document and invoice OCR, field-level review, reimbursement sets and export. The current release focuses on invoices; contracts, payment receipts and other documents follow.

- **Entry**: the "Invoice Manager" page in the VOS sidebar, opened in a same-origin iframe.
- **Recognition**: digital PDFs use the embedded text layer; images and scans use local OCR. The Chinese model is downloaded on first use and cached in app storage.
- **LLM (optional)**: add any OpenAI-compatible API key in the app settings to enable field merging and correction. Upload, OCR, review and export work without it.
- **Data**: invoice records and original files live in the app's private database volume and survive upgrades.

## First run

1. Open the app and upload PDF / JPG / PNG invoices.
2. Review fields on the detail page; low-confidence fields are highlighted.
3. Select invoices to group them into reimbursement sets or export Excel / CSV.

## Notes

- This version uses local OCR only; no extra model service is required.
- Per-user isolation is still in progress. Do not share one installation across real users yet.
