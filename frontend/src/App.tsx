import { useState, useEffect, useCallback } from 'react';
import { BrowserRouter, Routes, Route, useParams } from 'react-router-dom';
import UploadPage from './pages/UploadPage';
import InvoiceListPage from './pages/InvoiceListPage';
import InvoiceDetailPage from './pages/InvoiceDetailPage';
import ReimbursementSetsPage from './pages/ReimbursementSetsPage';
import ExtractPage from './pages/ExtractPage';
import NodesPage from './pages/NodesPage';
import ApiDocsPage from './pages/ApiDocsPage';
import LLMConfigModal from './components/LLMConfigModal';
import CommandPalette from './components/CommandPalette';
import { MainLayout } from './components/layout';
import {
  appBasePath,
  getLLMStatus,
  getFilteredStatistics,
  listReimbursementSets,
  getOcrModelStatus,
  getNodeAdminMe,
} from './services/api';
import type { LLMStatusResponse, OcrModelStatus } from './types/invoice';

function InvoiceDetailRoute() {
  const { id } = useParams<{ id: string }>();
  return <InvoiceDetailPage key={id || 'none'} />;
}

function AppContent() {
  const [llmConfigOpen, setLlmConfigOpen] = useState(false);
  const [cmdPaletteOpen, setCmdPaletteOpen] = useState(false);
  const [llmStatus, setLlmStatus] = useState<LLMStatusResponse | null>(null);
  const [pendingAlertCount, setPendingAlertCount] = useState(0);
  const [reimbursementSetCount, setReimbursementSetCount] = useState(0);
  const [ocrModel, setOcrModel] = useState<OcrModelStatus | null>(null);
  const [isAdmin, setIsAdmin] = useState(false);

  const refreshShellState = useCallback(async () => {
    try {
      const [status, stats, sets] = await Promise.all([
        getLLMStatus(),
        getFilteredStatistics(),
        listReimbursementSets(),
      ]);
      setLlmStatus(status);
      const pending = stats.global_counts?.pending ?? stats.pending_count ?? 0;
      const dup = stats.global_counts?.duplicate ?? stats.duplicate_count ?? 0;
      setPendingAlertCount(pending + dup);
      setReimbursementSetCount(sets.length);
    } catch (error) {
      console.error('Failed to refresh shell state:', error);
    }
  }, []);

  useEffect(() => {
    void refreshShellState();
  }, [refreshShellState]);

  useEffect(() => {
    let cancelled = false;
    void getNodeAdminMe()
      .then((me) => {
        if (!cancelled) setIsAdmin(me.is_admin);
      })
      .catch(() => {
        if (!cancelled) setIsAdmin(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // GPU devices download the OCR vision model on first start. Poll until it is
  // ready so the banner clears on its own, then stop entirely.
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const status = await getOcrModelStatus();
        if (cancelled) return;
        setOcrModel(status);
        if (status.state === 'provisioning') {
          timer = window.setTimeout(tick, 5000);
        }
      } catch (error) {
        console.error('Failed to read OCR model status:', error);
      }
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  // Global Cmd+K / Ctrl+K listener + custom events from pages
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCmdPaletteOpen((prev) => !prev);
      }
    };
    const handleOpenCmd = () => setCmdPaletteOpen(true);
    const handleOpenSettings = () => setLlmConfigOpen(true);
    const handleRefreshCounts = () => {
      void refreshShellState();
    };

    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener('invoice:open-cmd', handleOpenCmd);
    window.addEventListener('invoice:open-settings', handleOpenSettings);
    window.addEventListener('invoice:refresh-shell', handleRefreshCounts);

    return () => {
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener('invoice:open-cmd', handleOpenCmd);
      window.removeEventListener('invoice:open-settings', handleOpenSettings);
      window.removeEventListener('invoice:refresh-shell', handleRefreshCounts);
    };
  }, [refreshShellState]);

  const handleLLMConfigured = async () => {
    await refreshShellState();
  };

  return (
    <MainLayout
      llmStatus={llmStatus}
      pendingAlertCount={pendingAlertCount}
      reimbursementSetCount={reimbursementSetCount}
      ocrModel={ocrModel}
      isAdmin={isAdmin}
      onOpenLLMConfig={() => setLlmConfigOpen(true)}
    >
      <Routes>
        <Route path="/" element={<InvoiceListPage />} />
        <Route path="/upload" element={<UploadPage />} />
        <Route path="/extract" element={<ExtractPage />} />
        <Route path="/nodes" element={<NodesPage />} />
        <Route path="/reimbursement-sets" element={<ReimbursementSetsPage />} />
        <Route path="/invoices/:id" element={<InvoiceDetailRoute />} />
        <Route path="/docs" element={<ApiDocsPage />} />
      </Routes>

      <LLMConfigModal
        open={llmConfigOpen}
        isAdmin={isAdmin}
        onClose={() => setLlmConfigOpen(false)}
        onConfigured={handleLLMConfigured}
      />

      <CommandPalette
        open={cmdPaletteOpen}
        onClose={() => setCmdPaletteOpen(false)}
        onOpenSettings={() => setLlmConfigOpen(true)}
        reimbursementSetCount={reimbursementSetCount}
      />
    </MainLayout>
  );
}

function App() {
  return (
    <BrowserRouter basename={appBasePath || undefined}>
      <AppContent />
    </BrowserRouter>
  );
}

export default App;
