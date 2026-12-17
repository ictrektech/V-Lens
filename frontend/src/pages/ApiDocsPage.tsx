import { appBasePath } from '../services/api';

export default function ApiDocsPage() {
  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        height: '100vh',
        padding: '16px 24px 24px',
        boxSizing: 'border-box',
      }}
    >
      <h1 style={{ margin: '0 0 12px', fontSize: 20, color: 'var(--text-primary)' }}>
        API 文档
      </h1>
      <iframe
        src={`${appBasePath}/docs`}
        title="API 文档"
        style={{ flex: 1, width: '100%', border: 0, borderRadius: 8, background: '#fff' }}
      />
    </div>
  );
}
