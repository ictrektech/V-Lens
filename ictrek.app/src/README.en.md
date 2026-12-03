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

## OCR nodes and model weights

V-Lens uses the primary node by default. On GPU profiles, it pulls PaddleOCR-VL weights through V-Scheduler's Model Hub and imports them into the primary node's Ollama runtime. CPU profiles use the PP-OCRv4 weights included with V-Lens.

1. As a VOS administrator, open **Nodes** and find a branch node already added to V-Scheduler. Choose **Deploy** to have V-Scheduler start the dedicated OCR worker for the node's profile.
2. The worker imports weights from the local or NFS Model Hub export mounted by V-Scheduler. Prepare the model in the relevant Model Hub. Open the **OCR models** cards for the model source and nodes. Choose a node or **Model weights** to check status and retry preparation.
3. Ready models register automatically with V-Scheduler. Choose **Set as default OCR node** to change the V-Lens default and **Use primary node** to restore it.
4. Open **About → API documentation** from the sidebar. Use `GET /api/ocr/models` to read the model cards. Administrators can retry the primary node with a bodyless `POST /api/ocr/model/prepare`, check `GET /api/nodes/deployments/{deployment_id}/health`, retry with a bodyless `POST /api/nodes/deployments/{deployment_id}/weights`, or set the default with `PUT /api/nodes/ocr-selection`. An empty deployment ID selects the primary node.

## Notes

- Per-user isolation is still in progress. Do not share one installation across real users yet.
