"""Structured field extraction from invoice text and OCR line metadata."""

import logging
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Thread lock for singleton initialization
_extractor_lock = threading.Lock()


class FieldExtractor:
    """Extracts structured fields from invoice text (Chinese and English)."""

    # Regex patterns for Chinese invoice fields
    # Note: OCR engines often read two-column invoices in interleaved order
    # This causes buyer/seller info to be mixed. We use position-based extraction.
    PATTERNS_CN = {
        'invoice_number': r'发票号码[：:]\s*(\d+)',
        'invoice_code': r'发票代码[：:]\s*(\d+)',
        'issue_date': r'开票日期[：:]\s*(\d{4}年\d{1,2}月\d{1,2}日|\d{4}-\d{1,2}-\d{1,2})',
        # For buyer/seller, we use special extraction in extract_fields() method
        # These patterns are placeholders - actual extraction uses _extract_buyer_seller()
        'buyer_name': None,  # Extracted specially
        'buyer_tax_id': None,  # Extracted specially
        'seller_name': None,  # Extracted specially
        'seller_tax_id': None,  # Extracted specially
        # Match items with * markers in Chinese invoices
        # Format is typically *类别*商品名称, we want to capture "类别*商品名称"
        # Example: *家具*办公椅 → captures "家具*办公椅"
        # Electronic invoices often print a plain "项目名称：办公用品" instead.
        'item_name': r'(?:[＊*]([^＊*\n]+(?:[＊*][^＊*\n]+)*)|项目名称[：:]\s*([^\n]+))',
        'total_with_tax': r'(?:小写|价税合计)[）)（(]*[：:]?\s*((?:[-－−]\s*)?[¥￥]?\s*(?:[-－−]\s*)?\d[\d,.]*)',
        'amount': r'(?:合\s*计|金\s*额)[：:]?\s*((?:[-－−]\s*)?[¥￥]?\s*(?:[-－−]\s*)?\d[\d,.]*)',
        'tax_amount': r'(?:税\s*额[：:]?\s*((?:[-－−]\s*)?[¥￥]?\s*(?:[-－−]\s*)?\d[\d,.]*)|(?:[-－−]\s*)?[¥￥]\s*(?:[-－−]\s*)?\d[\d,.]*\s*((?:[-－−]\s*)?[¥￥]\s*(?:[-－−]\s*)?\d[\d,.]*))',
        # A tax rate is a percentage or an explicit exemption; a bare number
        # after a column header is the amount, not the rate.
        'tax_rate': r'(?:税率[/／征收率]*[：:]?\s*(\d+(?:\.\d+)?%|免税)|(?<![\d.])(\d{1,2}(?:\.\d+)?%)|(免税))',
    }

    # Regex patterns for English invoice fields
    PATTERNS_EN = {
        'invoice_number': r'(?:Invoice\s*#?|INV[_-]?|#)\s*[:#]?\s*([A-Z0-9_-]+)',
        'issue_date': r'(?:Date|Invoice\s+Date)[:\s]+([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2})',
        'buyer_name': r'Bill\s*To[:\s]*\n(?:.*\n)*?([A-Za-z][A-Za-z0-9\s]+?)(?:\n\d|\n[A-Z][a-z])',
        'seller_name': r'INVOICE\n#[^\n]+\n([A-Za-z][A-Za-z\s]+)',
        'total_with_tax': r'(?:\bTotal|Balance\s+Due|Amount\s+Due)[:\s]*((?:[-－−]\s*)?\$?\s*(?:[-－−]\s*)?\d[\d,.]*)',
        'amount': r'(?:Subtotal)[:\s]*((?:[-－−]\s*)?\$?\s*(?:[-－−]\s*)?\d[\d,.]*)',
    }

    def _is_chinese_invoice(self, text: str) -> bool:
        """Detect if the invoice is in Chinese."""
        chinese_keywords = ['发票', '购买方', '销售方', '税额', '价税合计', '纳税人']
        return any(kw in text for kw in chinese_keywords)

    def _find_label_positions(self, text: str) -> Dict[str, list[int]]:
        """Find positions of buyer/seller label markers in text.

        Returns:
            Dictionary with 'buyer' and 'seller' keys, each containing
            list of character positions where labels were found.
        """
        # Define label markers for buyer and seller
        buyer_labels = ['购买方', '购方', '购货单位']
        # Seller labels include contextual markers that only appear in seller section
        seller_labels = ['销售方', '销方', '销货单位', '开票人', '收款人', '复核']

        positions: Dict[str, list[int]] = {'buyer': [], 'seller': []}

        for label in buyer_labels:
            for match in re.finditer(re.escape(label), text):
                positions['buyer'].append(match.start())

        for label in seller_labels:
            for match in re.finditer(re.escape(label), text):
                positions['seller'].append(match.start())

        # Handle vertical text format: 购/买/方 or 销/售/方 (with spaces/newlines)
        vertical_buyer = re.finditer(r'购\s*买\s*方', text)
        for match in vertical_buyer:
            positions['buyer'].append(match.start())

        vertical_seller = re.finditer(r'销\s*售\s*方', text)
        for match in vertical_seller:
            positions['seller'].append(match.start())

        # Handle spaced labels like "购 名称" / "销 名称" and "买 方" / "售 方"
        for match in re.finditer(r'购\s*名\s*称', text):
            positions['buyer'].append(match.start())
        for match in re.finditer(r'销\s*名\s*称', text):
            positions['seller'].append(match.start())
        for match in re.finditer(r'买\s*方', text):
            positions['buyer'].append(match.start())
        for match in re.finditer(r'售\s*方', text):
            positions['seller'].append(match.start())

        return positions

    def _find_label_positions_from_lines(self, lines: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        """Find buyer/seller label lines using OCR line metadata."""
        buyer_labels = ['购买方', '购方', '购货单位']
        seller_labels = ['销售方', '销方', '销货单位', '开票人', '收款人', '复核']
        buyer_patterns = [
            r'购\s*买\s*方',
            r'购\s*名\s*称',
            r'买\s*方',
        ]
        seller_patterns = [
            r'销\s*售\s*方',
            r'销\s*名\s*称',
            r'售\s*方',
        ]

        positions: Dict[str, List[Dict[str, Any]]] = {'buyer': [], 'seller': []}

        for line in lines:
            text = line.get("text", "")
            if any(label in text for label in buyer_labels) or any(re.search(pat, text) for pat in buyer_patterns):
                positions['buyer'].append(line)
            if any(label in text for label in seller_labels) or any(re.search(pat, text) for pat in seller_patterns):
                positions['seller'].append(line)

        return positions

    def _line_distance(self, line: Dict[str, Any], label_line: Dict[str, Any]) -> float:
        """Calculate weighted distance between a line and a label line."""
        dy = abs(line["center_y"] - label_line["center_y"])
        dx = abs(line["center_x"] - label_line["center_x"])
        return dy + (dx * 0.3)

    def _classify_line_by_labels(self, line: Dict[str, Any], label_lines: Dict[str, List[Dict[str, Any]]]) -> Optional[str]:
        """Classify a line as buyer or seller based on nearest label line."""
        buyer_lines = label_lines.get("buyer", [])
        seller_lines = label_lines.get("seller", [])

        def min_distance(lines: List[Dict[str, Any]]) -> float:
            if not lines:
                return float('inf')
            return min(self._line_distance(line, label) for label in lines)

        buyer_dist = min_distance(buyer_lines)
        seller_dist = min_distance(seller_lines)

        if buyer_dist == float('inf') and seller_dist == float('inf'):
            return None

        max_dist = max(buyer_dist, seller_dist)
        if max_dist and abs(buyer_dist - seller_dist) / max_dist < 0.15:
            return None

        return 'buyer' if buyer_dist < seller_dist else 'seller'

    def _min_label_distance(
        self,
        line: Dict[str, Any],
        label_lines: Dict[str, List[Dict[str, Any]]],
        label_key: str
    ) -> float:
        lines = label_lines.get(label_key, [])
        if not lines:
            return float('inf')
        return min(self._line_distance(line, label) for label in lines)

    def _normalize_line_text(self, text: str) -> str:
        """Normalize OCR line text for matching."""
        return re.sub(r'\s+', '', text or '')

    def _parse_inline_buyer_seller_names(self, text: str) -> Tuple[Optional[str], Optional[str]]:
        """Parse buyer/seller names from inline label text."""
        match = re.search(r'购\s*名\s*称[：:]\s*(.+?)\s*销\s*名\s*称[：:]\s*(.+)', text)
        if not match:
            return None, None
        buyer_name = self._clean_chinese_spaces(match.group(1))
        seller_name = self._clean_chinese_spaces(match.group(2))
        return buyer_name, seller_name

    def _find_line_for_value(self, value: str, lines: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Find the line containing the given value."""
        if not value:
            return None
        normalized_value = self._normalize_line_text(value)
        for line in lines:
            line_text = line.get("text", "")
            if value in line_text:
                return line
            if normalized_value and normalized_value in self._normalize_line_text(line_text):
                return line
        return None

    def _classify_by_proximity(self, item_pos: int, label_positions: Dict[str, list[int]]) -> str:
        """Classify an item as 'buyer' or 'seller' based on nearest label.

        Args:
            item_pos: Character position of the item (company name or tax ID)
            label_positions: Dictionary from _find_label_positions()

        Returns:
            'buyer' or 'seller' based on which label is closer
        """
        def previous(positions: list[int]) -> Optional[int]:
            candidates = [pos for pos in positions if pos <= item_pos]
            return max(candidates) if candidates else None

        # Invoices print a section marker and then its values, so a value
        # belongs to the nearest marker **above** it.  Nearest-by-distance gets
        # this wrong whenever the next section starts one line below the value.
        buyer_previous = previous(label_positions['buyer'])
        seller_previous = previous(label_positions['seller'])
        if buyer_previous is not None and seller_previous is not None:
            return 'buyer' if buyer_previous > seller_previous else 'seller'
        if buyer_previous is not None:
            return 'buyer'
        if seller_previous is not None:
            return 'seller'

        def min_distance(positions: list[int]) -> float:
            if not positions:
                return float('inf')
            return min(abs(item_pos - pos) for pos in positions)

        buyer_dist = min_distance(label_positions['buyer'])
        seller_dist = min_distance(label_positions['seller'])

        return 'buyer' if buyer_dist < seller_dist else 'seller'

    def _extract_buyer_seller(self, text: str, lines: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Optional[str]]:
        """Extract buyer and seller info using label proximity.

        Uses context-aware extraction based on proximity to label markers
        (购买方/销售方) rather than relying on match order. This handles
        interleaved column reading correctly.

        Args:
            text: OCR extracted text

        Returns:
            Dictionary with buyer_name, buyer_tax_id, seller_name, seller_tax_id
        """
        result = {
            'buyer_name': None,
            'buyer_tax_id': None,
            'seller_name': None,
            'seller_tax_id': None,
        }

        label_positions = self._find_label_positions(text)
        has_labels = bool(label_positions['buyer'] or label_positions['seller'])

        line_labels = None
        if lines:
            line_labels = self._find_label_positions_from_lines(lines)

        if line_labels and line_labels['buyer'] and line_labels['seller']:
            line_result = self._extract_buyer_seller_from_lines(lines, line_labels)
            result.update({k: v for k, v in line_result.items() if v})

        if has_labels:
            text_result = self._extract_buyer_seller_from_text(text, label_positions)
            for key, value in text_result.items():
                # Section-scoped text extraction follows the printed marker
                # order; line extraction works on the same value with only a
                # box, so the text answer wins when both are present.
                if value:
                    result[key] = value

        if not all(result.values()):
            fallback = self._extract_buyer_seller_fallback(text)
            for key, value in fallback.items():
                if not result.get(key) and value:
                    result[key] = value

        if line_labels and (line_labels['buyer'] and line_labels['seller']):
            result = self._swap_if_needed(result, lines, line_labels)

        if not has_labels and not (line_labels and (line_labels['buyer'] or line_labels['seller'])):
            logger.info("No buyer/seller labels found, using position-based fallback")

        return result

    def _extract_buyer_seller_from_text(
        self,
        text: str,
        label_positions: Dict[str, list[int]]
    ) -> Dict[str, Optional[str]]:
        """Extract buyer/seller using label proximity in text."""
        result = {
            'buyer_name': None,
            'buyer_tax_id': None,
            'seller_name': None,
            'seller_tax_id': None,
        }

        for line in text.splitlines():
            if '购' in line and '销' in line:
                buyer_name, seller_name = self._parse_inline_buyer_seller_names(line)
                if buyer_name:
                    result['buyer_name'] = buyer_name
                if seller_name:
                    result['seller_name'] = seller_name
                if result['buyer_name'] or result['seller_name']:
                    break

        name_pattern = r'(?:名\s*)?称[：:]\s*(.+)$'
        name_matches = [(m.start(), m.group(1)) for m in re.finditer(name_pattern, text, re.MULTILINE)]

        if name_matches and not (result['buyer_name'] and result['seller_name']):
            buyers = []
            sellers = []

            for pos, name in name_matches:
                classification = self._classify_by_proximity(pos, label_positions)
                cleaned_name = self._clean_chinese_spaces(name)
                if classification == 'buyer':
                    buyers.append(cleaned_name)
                else:
                    sellers.append(cleaned_name)

            if buyers:
                result['buyer_name'] = buyers[0]
            if sellers:
                result['seller_name'] = sellers[0]

            logger.info(f"Label-based extraction: buyer={result['buyer_name']}, seller={result['seller_name']}")

        tax_id_pattern = r'(?:纳税人识别号|统一社会信用代码|税号)[：:]\s*([A-Z0-9]{15,20})'
        if not result['buyer_tax_id'] and not result['seller_tax_id']:
            for line in text.splitlines():
                line_matches = re.findall(tax_id_pattern, line, re.IGNORECASE)
                if len(line_matches) >= 2:
                    result['buyer_tax_id'] = line_matches[0].strip()
                    result['seller_tax_id'] = line_matches[1].strip()
                    break

        tax_matches = [(m.start(), m.group(1)) for m in re.finditer(tax_id_pattern, text, re.IGNORECASE)]

        if tax_matches and not (result['buyer_tax_id'] and result['seller_tax_id']):
            buyer_tax_ids = []
            seller_tax_ids = []

            for pos, tax_id in tax_matches:
                classification = self._classify_by_proximity(pos, label_positions)
                if classification == 'buyer':
                    buyer_tax_ids.append(tax_id.strip())
                else:
                    seller_tax_ids.append(tax_id.strip())

            if buyer_tax_ids:
                result['buyer_tax_id'] = buyer_tax_ids[0]
            if seller_tax_ids:
                result['seller_tax_id'] = seller_tax_ids[0]

        return result

    def _extract_buyer_seller_from_lines(
        self,
        lines: List[Dict[str, Any]],
        label_lines: Dict[str, List[Dict[str, Any]]]
    ) -> Dict[str, Optional[str]]:
        """Extract buyer/seller fields from OCR lines using label proximity."""
        result = {
            'buyer_name': None,
            'buyer_tax_id': None,
            'seller_name': None,
            'seller_tax_id': None,
        }

        buyers: List[Tuple[float, str]] = []
        sellers: List[Tuple[float, str]] = []
        buyer_tax_ids: List[Tuple[float, str]] = []
        seller_tax_ids: List[Tuple[float, str]] = []

        name_pattern = r'(?:名\s*)?称[：:]\s*(.+)$'
        tax_id_pattern = r'(?:纳税人识别号|统一社会信用代码|税号)[：:]\s*([A-Z0-9]{15,20})'

        for line in lines:
            text = line.get("text", "")
            inline_buyer, inline_seller = self._parse_inline_buyer_seller_names(text)
            if inline_buyer or inline_seller:
                if inline_buyer and not result['buyer_name']:
                    result['buyer_name'] = inline_buyer
                if inline_seller and not result['seller_name']:
                    result['seller_name'] = inline_seller
            name_match = re.search(name_pattern, text)
            tax_match = re.search(tax_id_pattern, text, re.IGNORECASE)

            classification = self._classify_line_by_labels(line, label_lines)
            if name_match and classification:
                cleaned_name = self._clean_chinese_spaces(name_match.group(1))
                if classification == 'buyer':
                    buyers.append((self._min_label_distance(line, label_lines, 'buyer'), cleaned_name))
                else:
                    sellers.append((self._min_label_distance(line, label_lines, 'seller'), cleaned_name))

            if tax_match and classification:
                tax_id = tax_match.group(1).strip()
                if classification == 'buyer':
                    buyer_tax_ids.append((self._min_label_distance(line, label_lines, 'buyer'), tax_id))
                else:
                    seller_tax_ids.append((self._min_label_distance(line, label_lines, 'seller'), tax_id))

        if buyers:
            result['buyer_name'] = sorted(buyers, key=lambda x: x[0])[0][1]
        if sellers:
            result['seller_name'] = sorted(sellers, key=lambda x: x[0])[0][1]
        if buyer_tax_ids:
            result['buyer_tax_id'] = sorted(buyer_tax_ids, key=lambda x: x[0])[0][1]
        if seller_tax_ids:
            result['seller_tax_id'] = sorted(seller_tax_ids, key=lambda x: x[0])[0][1]

        return result

    def _swap_if_needed(
        self,
        result: Dict[str, Optional[str]],
        lines: List[Dict[str, Any]],
        label_lines: Dict[str, List[Dict[str, Any]]]
    ) -> Dict[str, Optional[str]]:
        """Swap buyer/seller fields when label proximity indicates reversal."""
        buyer_name = result.get("buyer_name")
        seller_name = result.get("seller_name")

        if buyer_name and seller_name:
            buyer_line = self._find_line_for_value(buyer_name, lines)
            seller_line = self._find_line_for_value(seller_name, lines)
            if buyer_line and seller_line:
                buyer_class = self._classify_line_by_labels(buyer_line, label_lines)
                seller_class = self._classify_line_by_labels(seller_line, label_lines)
                if buyer_class == 'seller' and seller_class == 'buyer':
                    result["buyer_name"], result["seller_name"] = seller_name, buyer_name
                    logger.info("Swapped buyer/seller names based on label proximity")

        buyer_tax = result.get("buyer_tax_id")
        seller_tax = result.get("seller_tax_id")
        if buyer_tax and seller_tax:
            buyer_line = self._find_line_for_value(buyer_tax, lines)
            seller_line = self._find_line_for_value(seller_tax, lines)
            if buyer_line and seller_line:
                buyer_class = self._classify_line_by_labels(buyer_line, label_lines)
                seller_class = self._classify_line_by_labels(seller_line, label_lines)
                if buyer_class == 'seller' and seller_class == 'buyer':
                    result["buyer_tax_id"], result["seller_tax_id"] = seller_tax, buyer_tax
                    logger.info("Swapped buyer/seller tax IDs based on label proximity")

        return result

    def _extract_buyer_seller_fallback(self, text: str) -> Dict[str, Optional[str]]:
        """Fallback position-based extraction when no labels found.

        Uses original logic: first company name = buyer, second = seller.
        """
        result = {
            'buyer_name': None,
            'buyer_tax_id': None,
            'seller_name': None,
            'seller_tax_id': None,
        }

        # Pattern to match company names
        name_pattern = r'(?:名\s*)?称[：:]\s*([^销购\n]*?(?:有限公司|股份公司|集团|公司))'
        name_matches = re.findall(name_pattern, text)

        if len(name_matches) >= 2:
            result['buyer_name'] = self._clean_chinese_spaces(name_matches[0])
            result['seller_name'] = self._clean_chinese_spaces(name_matches[1])
            logger.info(f"Position-based fallback: buyer={result['buyer_name']}, seller={result['seller_name']}")
        elif len(name_matches) == 1:
            cleaned_name = self._clean_chinese_spaces(name_matches[0])
            # Try to determine from context
            if '购' in text[:text.find(name_matches[0])] if name_matches[0] in text else False:
                result['buyer_name'] = cleaned_name
            else:
                result['seller_name'] = cleaned_name

        # Tax IDs - position based
        tax_id_pattern = r'(?:纳税人识别号|统一社会信用代码|税号)[：:]\s*([A-Z0-9]{15,20})'
        tax_matches = re.findall(tax_id_pattern, text, re.IGNORECASE)

        if len(tax_matches) >= 2:
            result['buyer_tax_id'] = tax_matches[0].strip()
            result['seller_tax_id'] = tax_matches[1].strip()
        elif len(tax_matches) == 1:
            if result['buyer_name'] and not result['seller_name']:
                result['buyer_tax_id'] = tax_matches[0].strip()
            elif result['seller_name'] and not result['buyer_name']:
                result['seller_tax_id'] = tax_matches[0].strip()

        # Ultimate fallback: simpler pattern
        if not result['buyer_name'] and not result['seller_name']:
            simple_pattern = r'([^\n]*(?:有限公司|股份公司))'
            simple_matches = re.findall(simple_pattern, text)
            if len(simple_matches) >= 2:
                result['buyer_name'] = self._clean_chinese_spaces(simple_matches[0])
                result['seller_name'] = self._clean_chinese_spaces(simple_matches[1])
                logger.info(f"Ultimate fallback: buyer={result['buyer_name']}, seller={result['seller_name']}")

        return result

    def _table_rows(self, text: str) -> List[List[str]]:
        """Return text rows, splitting pipe rows into cells.

        Vision models mix pipe-table rows with label lines that have no
        separators (``名称：...``); single-cell lines stay as rows so buyer and
        seller values before and after the table are not dropped.
        """
        rows: List[List[str]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                cells = [cell.strip() for cell in line.split("|") if cell.strip()]
                if not cells or all(set(cell) <= {"-", ":"} for cell in cells):
                    continue
                rows.append(cells)
            else:
                rows.append([line])
        return rows if any(len(row) >= 2 for row in rows) else []

    @staticmethod
    def _table_currency(cell: str) -> Optional[str]:
        match = re.search(r"([-－−]?)\s*[¥￥]\s*([-－−]?\s*\d[\d,.]*)", cell)
        if not match:
            return None
        prefix = match.group(1) or ""
        value = match.group(2).replace(" ", "")
        if value.startswith("-"):
            return "-" + value[1:].replace(",", "")
        sign = "-" if prefix in {"-", "－", "−"} else ""
        return sign + value.replace(",", "")

    @staticmethod
    def _table_number(cell: str) -> Optional[str]:
        value = cell.strip().replace(" ", "")
        if re.fullmatch(r"[-－−]?\d[\d,.]*", value):
            value = value.replace("－", "-").replace("−", "-").replace(",", "")
            return value
        return None

    @staticmethod
    def _table_is_company(cell: str) -> bool:
        if any(word in cell for word in ("购买方", "销售方", "地址", "银行", "电话", "账号", "名称", "税号")):
            return False
        if len(cell) < 4 or len(cell) > 40:
            return False
        return bool(re.search(r"公司|集团|店|中心|商行|经营部|工作室|事务所|医院|学校|院|厂", cell))

    @staticmethod
    def _table_inline_name(cell: str) -> Optional[str]:
        match = re.search(
            r"名\s*称\s*[:：]\s*(.+?)(?=\s*(?:统一社会信用代码|纳税人识别号|税号|销售方|购买方|销\s*名称|购\s*名称|$))",
            cell,
        )
        if not match:
            return None
        name = match.group(1).strip(" |")
        return name or None

    @staticmethod
    def _table_inline_tax(cell: str) -> Optional[str]:
        match = re.search(
            r"(?:统一社会信用代码(?:/纳税人识别号)?|纳税人识别号|税号)\s*[:：]\s*([0-9A-Za-z]{15,20})",
            cell,
            re.IGNORECASE,
        )
        if match:
            return match.group(1).strip()
        value = cell.strip()
        if re.fullmatch(r"[0-9A-Za-z]{15,20}", value):
            return value
        return None

    def _extract_table_fields(self, text: str) -> Dict[str, Any]:
        """Recover invoice fields from row-structured OCR table text.

        Vision models output tables as markdown/HTML rows.  A row keeps the
        buyer/seller cells and amount columns on one line, which the plain
        text patterns cannot associate; this pass only runs when pipe rows are
        present so plain-text snapshots keep their behaviour.
        """
        rows = self._table_rows(text)
        if not rows:
            return {}
        result: Dict[str, Any] = {}
        buyer_name = seller_name = buyer_tax = seller_tax = None

        def put_name(value: Optional[str], side: str) -> None:
            nonlocal buyer_name, seller_name
            if not value or value in {buyer_name, seller_name}:
                return
            value = self._clean_chinese_spaces(value)
            if side == "buyer":
                if not buyer_name:
                    buyer_name = value
                elif not seller_name:
                    seller_name = value
            else:
                if not seller_name:
                    seller_name = value
                elif not buyer_name:
                    buyer_name = value

        def put_tax(value: Optional[str], side: str) -> None:
            nonlocal buyer_tax, seller_tax
            if not value or value in {buyer_tax, seller_tax}:
                return
            if side == "buyer":
                if not buyer_tax:
                    buyer_tax = value
                elif not seller_tax:
                    seller_tax = value
            else:
                if not seller_tax:
                    seller_tax = value
                elif not buyer_tax:
                    buyer_tax = value

        for cells in rows:
            side = None
            for cell in cells:
                if "购买方信息" in cell:
                    side = "buyer"
                    rest = cell.replace("购买方信息", "", 1).strip()
                    if not rest:
                        continue
                    cell = rest
                elif "销售方信息" in cell:
                    side = "seller"
                    rest = cell.replace("销售方信息", "", 1).strip()
                    if not rest:
                        continue
                    cell = rest
                if side is None:
                    continue
                put_name(self._table_inline_name(cell), side)
                put_tax(self._table_inline_tax(cell), side)
                if self._table_is_company(cell):
                    put_name(cell, side)

        # Rows printed without section labels still list buyer then seller.
        if not buyer_name or not seller_name:
            names: List[str] = []
            taxes: List[str] = []
            for cells in rows:
                if any("购买方信息" in cell or "销售方信息" in cell for cell in cells):
                    continue
                for cell in cells:
                    name = self._table_inline_name(cell)
                    if name and name not in names:
                        names.append(name)
                        continue
                    tax = self._table_inline_tax(cell)
                    if tax and tax not in taxes:
                        taxes.append(tax)
                        continue
                    if self._table_is_company(cell) and cell not in names:
                        names.append(cell)
            if names and not buyer_name:
                buyer_name = self._clean_chinese_spaces(names[0])
            if len(names) >= 2 and not seller_name:
                seller_name = self._clean_chinese_spaces(names[1])
            if taxes and not buyer_tax:
                buyer_tax = taxes[0]
            if len(taxes) >= 2 and not seller_tax:
                seller_tax = taxes[1]

        result["buyer_name"] = buyer_name
        result["seller_name"] = seller_name
        result["buyer_tax_id"] = buyer_tax
        result["seller_tax_id"] = seller_tax

        for cells in rows:
            # Totals row: 合计 ¥87.13 ¥0.87 or 合计 | 1 | ¥87.13
            if any(re.sub(r"\s+", "", cell) in {"合计", "合计金额"} for cell in cells):
                currencies = [value for cell in cells if (value := self._table_currency(cell))]
                if currencies:
                    result.setdefault("amount", currencies[0])
                    if len(currencies) >= 2:
                        result.setdefault("tax_amount", currencies[1])
                else:
                    numbers = [
                        value for cell in cells
                        if (value := self._table_number(cell)) and "." in value
                    ]
                    if numbers:
                        result.setdefault("amount", numbers[0])

            # Tax-inclusive total row.
            if any("价税合计" in cell for cell in cells):
                currencies = [
                    self._table_currency(cell)
                    for cell in cells
                    if self._table_currency(cell)
                ]
                if currencies:
                    result["total_with_tax"] = currencies[-1]

            # Item row: cell like *类别*商品, numeric columns around it.
            item_index = next(
                (index for index, cell in enumerate(cells) if re.match(r"^[＊*][^＊*]+[＊*]", cell)),
                None,
            )
            if item_index is not None:
                item = cells[item_index].lstrip("＊*").strip()
                if item:
                    result["item_name"] = item
                rate = next(
                    (
                        cell for cell in cells[item_index + 1:]
                        if re.fullmatch(r"\d+(?:\.\d+)?%|免税", cell.strip())
                    ),
                    None,
                )
                if rate:
                    result["tax_rate"] = rate.strip()
                    rate_index = cells.index(rate)
                    if rate_index + 1 < len(cells):
                        tax_value = self._table_number(cells[rate_index + 1])
                        if tax_value and result.get("tax_amount") is None:
                            result["tax_amount"] = tax_value
        return {key: value for key, value in result.items() if value}

    def extract_fields(self, text: str, lines: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Extract all invoice fields from OCR text.

        Args:
            text: OCR extracted text
            lines: OCR line metadata (with bounding boxes)

        Returns:
            Dictionary of extracted fields
        """
        fields = {}

        # Log OCR text for debugging (first 500 chars)
        logger.debug(f"OCR text (first 500 chars): {text[:500]}")

        is_chinese = self._is_chinese_invoice(text)

        # Choose pattern set based on language detection
        if is_chinese:
            patterns = self.PATTERNS_CN
        else:
            patterns = self.PATTERNS_EN

        for field_name, pattern in patterns.items():
            # Skip fields with None pattern (they need special extraction)
            if pattern is None:
                fields[field_name] = None
                continue

            try:
                match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
                if match:
                    # Handle patterns with multiple capture groups (alternation)
                    # Use the first non-None group
                    value = None
                    for i in range(1, len(match.groups()) + 1):
                        if match.group(i):
                            value = match.group(i).strip()
                            break
                    fields[field_name] = self._clean_value(value, field_name) if value else None
                else:
                    fields[field_name] = None
            except Exception as e:
                logger.warning(f"Failed to extract {field_name}: {e}")
                fields[field_name] = None

        # For Chinese invoices, use position-based extraction for buyer/seller
        if is_chinese:
            buyer_seller = self._extract_buyer_seller(text, lines)
            fields['buyer_name'] = buyer_seller['buyer_name']
            fields['buyer_tax_id'] = buyer_seller['buyer_tax_id']
            fields['seller_name'] = buyer_seller['seller_name']
            fields['seller_tax_id'] = buyer_seller['seller_tax_id']
            table_fields = self._extract_table_fields(text)
            for key, value in table_fields.items():
                if value and key in fields:
                    fields[key] = self._clean_value(value, key)

        # Log extraction results for debugging
        logger.info(f"OCR extracted: buyer={fields.get('buyer_name')}, seller={fields.get('seller_name')}")

        return fields

    def _clean_chinese_spaces(self, text: str) -> str:
        """Remove extra spaces between Chinese characters.

        PDF text extraction often adds spaces between Chinese characters
        due to font/layout issues. This function removes those spaces
        while preserving spaces around English text.

        Examples:
            "深圳那时餐 饮管理有限公司" → "深圳那时餐饮管理有限公司"
            "餐 饮服 务" → "餐饮服务"
        """
        if not text:
            return text

        # Pattern: Chinese char + space(s) + Chinese char
        # Remove spaces between Chinese characters
        # Chinese Unicode range: \u4e00-\u9fff (CJK Unified Ideographs)
        cleaned = re.sub(r'([\u4e00-\u9fff])\s+([\u4e00-\u9fff])', r'\1\2', text)

        # May need multiple passes for consecutive spaces
        while re.search(r'[\u4e00-\u9fff]\s+[\u4e00-\u9fff]', cleaned):
            cleaned = re.sub(r'([\u4e00-\u9fff])\s+([\u4e00-\u9fff])', r'\1\2', cleaned)

        return cleaned.strip()

    def _clean_value(self, value: str, field_name: str) -> Any:
        """Clean and convert field value to appropriate type."""
        if not value:
            return None

        # Parse date fields
        if field_name == 'issue_date':
            return self._parse_date(value)

        # Parse currency fields
        if field_name in ['total_with_tax', 'amount', 'tax_amount']:
            return self._parse_currency(value)

        # Clean Chinese text fields (remove extra spaces)
        if field_name in ['buyer_name', 'seller_name', 'item_name']:
            return self._clean_chinese_spaces(value)

        return value

    def _parse_date(self, date_str: str) -> Optional[str]:
        """Parse date string to ISO format (supports Chinese and English)."""
        if not date_str:
            return None

        # Handle Chinese date format (年月日)
        date_str = date_str.replace("年", "-").replace("月", "-").replace("日", "")
        date_str = date_str.replace("/", "-")

        # Try various date formats
        formats = [
            "%Y-%m-%d",           # 2018-08-13
            "%m-%d-%Y",           # 08-13-2018
            "%d-%m-%Y",           # 13-08-2018
            "%B %d, %Y",          # August 13, 2018
            "%b %d, %Y",          # Aug 13, 2018
            "%B %d %Y",           # August 13 2018
            "%b %d %Y",           # Aug 13 2018
        ]

        for fmt in formats:
            try:
                parsed = datetime.strptime(date_str.strip(), fmt)
                return parsed.strftime("%Y-%m-%d")
            except ValueError:
                continue

        return date_str

    def _parse_currency(self, currency_str: str) -> Optional[str]:
        """Parse currency string, return as string to preserve precision and sign."""
        if not currency_str:
            return None

        # Normalize full-width/Unicode minus signs to ASCII '-'
        normalized = currency_str.replace("－", "-").replace("−", "-")
        # Remove currency symbols, thousand separators, and whitespace
        cleaned = re.sub(r'[$¥￥,\s]', '', normalized)

        try:
            float(cleaned)
            return cleaned
        except ValueError:
            return currency_str


_field_extractor: Optional[FieldExtractor] = None


def get_field_extractor() -> FieldExtractor:
    """Get thread-safe FieldExtractor singleton."""
    global _field_extractor
    if _field_extractor is None:
        with _extractor_lock:
            # Double-check after acquiring lock
            if _field_extractor is None:
                _field_extractor = FieldExtractor()
    return _field_extractor
