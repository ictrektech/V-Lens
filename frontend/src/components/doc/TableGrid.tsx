import type { DocumentTable } from '../../types/document';
import styles from './TableGrid.module.css';

interface TableGridProps {
  table: DocumentTable;
}

export default function TableGrid({ table }: TableGridProps) {
  const cellMap = new Map<string, DocumentTable['cells'][number]>();
  let maxRow = Math.max(1, table.n_rows);
  let maxCol = Math.max(1, table.n_cols);

  for (const cell of table.cells) {
    cellMap.set(`${cell.row}:${cell.col}`, cell);
    maxRow = Math.max(maxRow, cell.row + Math.max(1, cell.rowspan));
    maxCol = Math.max(maxCol, cell.col + Math.max(1, cell.colspan));
  }

  const occupied = new Set<string>();

  return (
    <div className={styles.scroller}>
      <table className={styles.table}>
        <tbody>
          {Array.from({ length: maxRow }, (_, rowIndex) => (
            <tr key={rowIndex}>
              {Array.from({ length: maxCol }, (_, colIndex) => {
                const key = `${rowIndex}:${colIndex}`;
                if (occupied.has(key)) return null;

                const cell = cellMap.get(key);
                if (!cell) {
                  occupied.add(key);
                  return <td key={key} className={styles.emptyCell} />;
                }

                const rowSpan = Math.max(1, cell.rowspan);
                const colSpan = Math.max(1, cell.colspan);
                for (let r = rowIndex; r < rowIndex + rowSpan; r += 1) {
                  for (let c = colIndex; c < colIndex + colSpan; c += 1) {
                    occupied.add(`${r}:${c}`);
                  }
                }

                return (
                  <td
                    key={key}
                    rowSpan={rowSpan}
                    colSpan={colSpan}
                    className={rowIndex === 0 ? styles.headerCell : styles.cell}
                    title={cell.text || undefined}
                  >
                    {cell.text || '\u00A0'}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
