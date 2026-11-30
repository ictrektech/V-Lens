export interface DocumentLine {
  text: string;
  bbox: number[];
  confidence?: number | null;
}

export interface DocumentBlock {
  id: string;
  type: 'title' | 'text' | 'table' | 'figure' | string;
  bbox: number[];
  text: string;
  lines: DocumentLine[];
  table_id?: string | null;
}

export interface DocumentPage {
  page: number;
  width: number;
  height: number;
  unit: 'pt' | 'px' | string;
  blocks: DocumentBlock[];
}

export interface DocumentTableCell {
  row: number;
  col: number;
  rowspan: number;
  colspan: number;
  bbox?: number[] | null;
  text: string;
}

export interface DocumentTable {
  id: string;
  bbox?: number[] | null;
  n_rows: number;
  n_cols: number;
  cells: DocumentTableCell[];
  html?: string | null;
}

export interface DocumentMeta {
  filename: string;
  content_type: string;
  size_bytes: number;
  page_count: number;
  engine: string;
  bbox_unit: string;
  elapsed_ms: number;
  outputs: string[];
  warnings: string[];
}

export interface DocumentResult {
  document_id: string;
  text: string | null;
  tables: DocumentTable[] | null;
  fields: Record<string, unknown> | null;
  pages: DocumentPage[];
  meta: DocumentMeta;
}

export interface PolishResult {
  text: string;
  changed: boolean;
  provider?: string | null;
  model?: string | null;
  chunks: number;
  warnings: string[];
  elapsed_ms: number;
}

export type DocumentOutput = 'text' | 'tables' | 'layout';
