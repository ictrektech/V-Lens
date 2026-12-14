\# V-Lens

Document and invoice OCR, field-level review, reimbursement sets and export. The current release focuses on invoices; contracts, payment receipts and other documents follow.

- **Entry**: the "Invoice Manager" page in the VOS sidebar, opened in a same-origin iframe.
- **Recognition**: digital PDFs use the embedded text layer; images and scans use local OCR. The Chinese model is downloaded on first use and cached in app storage.
- **LLM (optional)**: add any OpenAI-compatible API key in the app settings to enable field merging and correction. Upload, OCR, review and export work without it.
- **Data**: invoice records and original files live in the app's private database volume and survive upgrades.

## Offline startup

Once installation has completed and the images are present locally, booting or restarting the app offline reuses those images without contacting the external registry; on cold boot Docker recreates the runtime directory without waiting for the platform to create it first.

## First run

1. Open the app and upload PDF / JPG / PNG invoices.
2. Review fields on the detail page; low-confidence fields are highlighted.
3. Select invoices to group them into reimbursement sets or export Excel / CSV.

## OCR models and weights

V-Lens uses the primary node by default. Under **Nodes → OCR models**, administrators can prepare PaddleOCR-VL 1.6, GLM-OCR or DeepSeek-OCR on a node with a ready V-Scheduler runtime. Self-managed nodes download in their own Model Hub. Other nodes use the NFS or copy setting in V-Scheduler. Ready models register automatically with the V-Lens OCR upstream and are selectable when processing an invoice.

The model card shows **Model ready** and **Registered**. Manage the runtime in **V-Scheduler → Node Management → Remote Node Backends**.

Open **About → API documentation** to find `GET /api/ocr/models`, `GET /api/ocr/managed/targets`, and `POST /api/ocr/managed/{node_id}/{model_id}/prepare`. The preparation API has an empty body. Use `primary` as the primary node ID and check status with the targets endpoint.

In **Nodes**, deploy or attach the Ollama backend on the selected node. Use **Download on node** for a node-managed Model Hub. NFS nodes register weights after primary verification and mount readability checks. A node policy change updates the ready model list. Administrators can deploy with `PUT /api/ocr/managed/{node_id}/runtime?mode=managed` or attach with `mode=existing`. Poll the target's `runtime_state` until it is `ready`.

## Notes

- Per-user isolation is still in progress. Do not share one installation across real users yet.

## V-Lens Auto through the gateway

With V-Scheduler 0.0.177 or later, V-Lens automatically registers the `v-lens-auto` OCR model. In V-Scheduler, open **Models & upstreams** and inspect its invocation example. Send a single image (PNG, JPEG, or WebP up to 10 MiB) to `POST /v1/ocr` as multipart `image` with `model=v-lens-auto`. V-Lens runs OCR selection and escalation. The response contains recognized text and text blocks. To extract structured invoice fields or use a PDF, call V-Lens's `POST /api/invoices/extract` with `model=auto`.
