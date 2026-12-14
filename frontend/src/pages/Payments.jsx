import { CheckCheck, ChevronDown, Coins, MoreVertical, Plus, Search, X, Settings2, Wallet } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import toast from 'react-hot-toast';
import api from '../api/axios';
import Pagination from '../components/Pagination';

const blankPayment = {
  id: '',
  customer_name: '',
  phone: '',
  amount: 0,
  payment_code: '',
  status: 'success',
  paid_at: '',
  provider: 'cash',
};

function toDate(value) {
  if (!value) return null;
  if (value._seconds) return new Date(value._seconds * 1000);
  if (value.seconds) return new Date(value.seconds * 1000);
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? null : date;
}

function formatKES(value) {
  return `Ksh ${Number(value || 0).toLocaleString('en-KE', { minimumFractionDigits: 2 })}`;
}

function formatDate(value) {
  const date = toDate(value);
  if (!date) return '-';
  return `${String(date.getDate()).padStart(2, '0')}.${String(date.getMonth() + 1).padStart(2, '0')}.${date.getFullYear()} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}

function sameDay(a, b) {
  return a && a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

function MetricCard({ title, value, helper }) {
  return (
    <div className="min-w-0 px-4 py-4 first:pl-5 last:pr-5" style={{ color: 'var(--app-text)' }}>
      <p className="text-[11px] font-medium uppercase tracking-wide text-[var(--app-muted)]">{title}</p>
      <p className="mt-2 truncate text-[22px] font-medium leading-tight tracking-tight">{formatKES(value)}</p>
      <p className="mt-2 text-xs font-normal text-[var(--app-muted)]">{helper}</p>
    </div>
  );
}

export default function Payments() {
  const [payments, setPayments] = useState([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState('');
  const [tab, setTab] = useState('checked');
  const [modalOpen, setModalOpen] = useState(false);
  const [draft, setDraft] = useState(blankPayment);
  const [paymentSettings, setPaymentSettings] = useState({
    methods: ['daraja_paybill'],
    businessNumber: '',
    payoutPhone: '',
    bankName: '',
    bankCode: '',
    bankAccount: '',
    bankDarajaShortcode: '',
    paynectaBankCode: '',
    paynectaTillNumber: '',
    settlementTillNumber: '',
    paynectaPaybillNumber: '',
    paynectaPaybillReference: '',
    settlementDestinationType: 'bank',
    collectionProvider: 'daraja',
    consumerKey: '',
    consumerSecret: '',
    hasConsumerKey: false,
    hasConsumerSecret: false,
    shortcode: '',
    passkey: '',
    hasPasskey: false,
    tillNumber: '',
    environment: 'production',
  });
  const [selectedMethod, setSelectedMethod] = useState('daraja_paybill');
  const [paynectaBanks, setPaynectaBanks] = useState([]);
  const [savingMethods, setSavingMethods] = useState(false);
  const [methodsOpen, setMethodsOpen] = useState(false);
  const [verificationOpen, setVerificationOpen] = useState(false);
  const [verificationCode, setVerificationCode] = useState('');
  const [passwordFallback, setPasswordFallback] = useState(false);
  const [paymentChangeId, setPaymentChangeId] = useState('');
  const [page, setPage] = useState(1);
  const pageSize = 10;
  const onlineMethod = (method) => {
    if (method === 'paybill') return 'daraja_paybill';
    if (method === 'buygoods') return 'daraja_buygoods';
    return method;
  };

  async function loadPayments() {
    setLoading(true);
    try {
      const { data } = await api.get('/payments?page_size=100');
      const records = Array.isArray(data) ? data : data.results || [];
      // The API can include older imported records first. Always put the most
      // recently paid/initiated record at the top of the operator table.
      setPayments([...records].sort((left, right) => {
        const leftTime = toDate(left.paid_at || left.initiated_at || left.created_at)?.getTime() || 0;
        const rightTime = toDate(right.paid_at || right.initiated_at || right.created_at)?.getTime() || 0;
        return rightTime - leftTime;
      }));
    } catch (error) {
      toast.error(error.response?.data?.message || 'Failed to load payments');
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadPayments();
    api.get('/settings/paynecta/banks').then(({ data }) => {
      setPaynectaBanks(Array.isArray(data.results) ? data.results : []);
    }).catch(() => {
      // Paynecta may intentionally be disabled for a deployment. The Daraja
      // settings must remain usable in that case.
    });
    api.get('/settings/business').then(({ data }) => {
      setPaymentSettings({
      methods: data.payment_methods || ['daraja_paybill'],
      businessNumber: data.business_number || '',
      payoutPhone: data.payout_phone || data.phone || '',
      bankName: data.bank_name || '',
      bankCode: data.bank_daraja_shortcode || '',
      bankAccount: data.bank_account_number || '',
      bankDarajaShortcode: data.bank_daraja_shortcode || '',
      paynectaBankCode: data.paynecta_bank_code || '',
      paynectaTillNumber: data.paynecta_till_number || data.daraja_settlement_till_number || '',
      settlementTillNumber: data.daraja_settlement_till_number || data.paynecta_till_number || '',
      paynectaPaybillNumber: data.paynecta_paybill_number || '',
      paynectaPaybillReference: data.paynecta_paybill_reference || '',
      settlementDestinationType: data.settlement_destination_type || 'bank',
      collectionProvider: data.collection_provider || 'daraja',
      consumerKey: '',
      consumerSecret: '',
      hasConsumerKey: Boolean(data.has_daraja_consumer_key),
      hasConsumerSecret: Boolean(data.has_daraja_consumer_secret),
      shortcode: data.daraja_shortcode || '',
      passkey: '',
      hasPasskey: Boolean(data.has_daraja_passkey),
      tillNumber: data.daraja_till_number || '',
      environment: data.daraja_environment || 'production',
      });
      const method = data.paynecta_payment_method || onlineMethod((data.payment_methods || [])[0]);
      const normalizedMethod = ['daraja_paybill', 'daraja_buygoods', 'paybill', 'till', 'bank', 'phone'].includes(method) ? method : 'bank';
      setSelectedMethod(data.collection_provider === 'paynecta' && normalizedMethod === 'phone' ? 'bank' : normalizedMethod);
    }).catch(() => {});
  }, []);

  const selectMethod = (method) => {
    // Keep the Paynecta Paybill destination distinct from the legacy
    // shorthand "paybill", which means Daraja elsewhere in the application.
    const normalized = method === 'paybill' ? 'paybill' : onlineMethod(method);
    setSelectedMethod(normalized);
    setPaymentSettings((current) => ({ ...current, methods: [normalized] }));
  };
  const savePaymentMethods = async () => {
    setSavingMethods(true);
    try {
      const { data: challenge } = await api.post('/settings/payment-change/request');
      setPasswordFallback(Boolean(challenge.password_fallback));
      setPaymentChangeId(challenge.challenge_id || '');
      setVerificationCode('');
      setVerificationOpen(true);
    } catch (error) {
      const responseMessage = error.response?.data?.message || error.response?.data?.error;
      toast.error(responseMessage || (error.response ? `Could not request verification (${error.response.status})` : error.message || 'Could not request verification'));
    } finally {
      setSavingMethods(false);
    }
  };

  const confirmPaymentMethods = async (event) => {
    event.preventDefault();
    if (!verificationCode.trim()) {
      toast.error(passwordFallback ? 'Enter your account password.' : 'Enter the verification code.');
      return;
    }
    setSavingMethods(true);
    try {
      const payload = {
        payment_methods: [selectedMethod],
        business_number: paymentSettings.businessNumber,
        payout_phone: paymentSettings.payoutPhone,
        bank_code: paymentSettings.bankCode,
        bank_name: paymentSettings.bankName,
        bank_account_number: paymentSettings.bankAccount,
        bank_daraja_shortcode: paymentSettings.bankDarajaShortcode,
        daraja_settlement_till_number: paymentSettings.settlementTillNumber,
        settlement_destination_type: selectedMethod === 'bank' ? 'bank' : (selectedMethod === 'phone' ? 'phone' : (selectedMethod === 'till' ? 'till' : paymentSettings.settlementDestinationType)),
        paynecta_payment_method: ['bank', 'till', 'paybill'].includes(selectedMethod) ? selectedMethod : '',
        paynecta_bank_code: paymentSettings.paynectaBankCode,
        paynecta_till_number: paymentSettings.paynectaTillNumber,
        paynecta_paybill_number: paymentSettings.paynectaPaybillNumber,
        paynecta_paybill_reference: paymentSettings.paynectaPaybillReference,
        ...(paymentSettings.consumerKey ? { daraja_consumer_key: paymentSettings.consumerKey } : {}),
        ...(paymentSettings.consumerSecret ? { daraja_consumer_secret: paymentSettings.consumerSecret } : {}),
        daraja_shortcode: paymentSettings.shortcode,
        ...(paymentSettings.passkey ? { daraja_passkey: paymentSettings.passkey } : {}),
        daraja_till_number: paymentSettings.tillNumber,
        daraja_environment: paymentSettings.environment,
        daraja_shortcode_type: onlineMethod(selectedMethod) === 'daraja_buygoods' ? 'CustomerBuyGoodsOnline' : 'CustomerPayBillOnline',
        payment_provider: 'mpesa',
      };
      if (passwordFallback) {
        payload.current_password = verificationCode.trim();
      } else {
        payload.payment_change_id = paymentChangeId;
        payload.payment_change_code = verificationCode.trim();
      }
      const { data } = await api.patch('/settings/business', payload);
      toast.success('Payment settings saved');
      setVerificationOpen(false);
      setMethodsOpen(false);
    } catch (error) {
      const responseMessage = error.response?.data?.message || error.response?.data?.error;
      toast.error(responseMessage || (error.response ? `Failed to save payment methods (${error.response.status})` : error.message || 'Failed to save payment methods'));
    }
    finally { setSavingMethods(false); }
  };

  const successfulPayments = useMemo(() => payments.filter((payment) => payment.status === 'success'), [payments]);

  const rows = useMemo(() => {
    const base = tab === 'checked' ? successfulPayments : payments.filter((payment) => payment.status !== 'success');
    const needle = query.toLowerCase();
    return base.filter((payment) => `${payment.customer_name || ''} ${payment.access_username || ''} ${payment.phone || ''} ${payment.payment_code || ''} ${payment.daraja_receipt_number || ''}`.toLowerCase().includes(needle));
  }, [payments, query, successfulPayments, tab]);
  const pagedRows = rows.slice((page - 1) * pageSize, page * pageSize);

  useEffect(() => {
    setPage(1);
  }, [query, tab]);

  useEffect(() => {
    setPage((current) => Math.min(current, Math.max(1, Math.ceil(rows.length / pageSize))));
  }, [rows.length]);

  const totals = useMemo(() => {
    const now = new Date();
    const weekStart = new Date(now);
    weekStart.setDate(now.getDate() - now.getDay());
    weekStart.setHours(0, 0, 0, 0);
    const monthStart = new Date(now.getFullYear(), now.getMonth(), 1);
    const sumSince = (start) => successfulPayments.reduce((sum, payment) => {
      const date = toDate(payment.paid_at || payment.created_at || payment.initiated_at);
      return date && date >= start ? sum + Number(payment.amount || 0) : sum;
    }, 0);
    return {
      daily: successfulPayments.reduce((sum, payment) => (sameDay(toDate(payment.paid_at || payment.created_at || payment.initiated_at), now) ? sum + Number(payment.amount || 0) : sum), 0),
      weekly: sumSince(weekStart),
      monthly: sumSince(monthStart),
    };
  }, [successfulPayments]);

  const openRecordPayment = () => {
    setDraft({ ...blankPayment, paid_at: new Date().toISOString().slice(0, 16) });
    setModalOpen(true);
  };

  const savePayment = (event) => {
    event.preventDefault();
    const payload = {
      ...draft,
      id: draft.id || `PAY-${Date.now().toString().slice(-5)}`,
      amount: Number(draft.amount || 0),
      payment_code: draft.payment_code || `MANUAL-${Date.now().toString().slice(-6)}`,
    };
    setPayments((current) => [payload, ...current]);
    setModalOpen(false);
    setDraft(blankPayment);
    toast.success('Payment recorded locally');
  };

  return (
    <div className="space-y-7">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <h1 className="text-xl font-semibold text-black">Payments</h1>
          <span className="inline-flex h-5 w-5 items-center justify-center rounded-full border border-slate-900 text-[10px]">i</span>
        </div>
        <div className="flex gap-2"><button type="button" className="btn-secondary" onClick={() => setMethodsOpen(true)}><Settings2 size={14} />Payment methods</button><button type="button" className="btn-primary h-9 px-4 shadow-md" onClick={openRecordPayment}>
          <Coins size={14} />
          Record Payment
        </button></div>
      </div>

      <section className="grid grid-cols-1 overflow-hidden rounded-2xl border border-[var(--app-border)] bg-[var(--app-panel)] sm:grid-cols-2 xl:grid-cols-4 [&>div]:border-b [&>div]:border-[var(--app-border)] sm:[&>div:nth-child(odd)]:border-r xl:[&>div]:border-b-0 xl:[&>div:not(:last-child)]:border-r">
        <MetricCard title="Daily Earnings" value={totals.daily} helper="Total earnings today" />
        <MetricCard title="Weekly Earnings" value={totals.weekly} helper="Total earnings this week" />
        <MetricCard title="Monthly Earnings" value={totals.monthly} helper="Total earnings this month" />
        <MetricCard title="Mobile Money (This Month)" value={totals.monthly} helper="Excluding voucher payments" />
      </section>

      {methodsOpen && <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4"><section className="theme-card max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-lg border p-5 shadow-xl">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div><h2 className="page-title text-base">Payment methods</h2></div>
          <button type="button" className="btn-secondary" onClick={() => setMethodsOpen(false)}>Close</button>
        </div>
        <label className="form-label mt-4">Payment method<select className="form-input min-h-11 px-4 py-2" value={selectedMethod} onChange={(e) => selectMethod(e.target.value)}><option value="daraja_paybill">Paybill — Daraja API</option><option value="daraja_buygoods">Till — Daraja API</option><option value="bank">Bank account</option><option value="till">Till</option><option value="paybill">Paybill</option>{paymentSettings.collectionProvider !== 'paynecta' && <option value="phone">Phone number</option>}</select></label>
        {selectedMethod === 'daraja_paybill' && <div className="mt-4 grid gap-3 sm:grid-cols-2 [&_.form-input]:min-h-11 [&_.form-input]:px-4 [&_.form-input]:py-2"><input className="form-input" placeholder="Consumer key" value={paymentSettings.consumerKey} onChange={(e) => setPaymentSettings((c) => ({ ...c, consumerKey: e.target.value }))} /><input className="form-input" type="password" placeholder="Consumer secret" value={paymentSettings.consumerSecret} onChange={(e) => setPaymentSettings((c) => ({ ...c, consumerSecret: e.target.value }))} /><input className="form-input" placeholder="M-Pesa shortcode" value={paymentSettings.shortcode} onChange={(e) => setPaymentSettings((c) => ({ ...c, shortcode: e.target.value }))} /><input className="form-input" value="CustomerPayBillOnline" readOnly /><input className="form-input" type="password" placeholder="M-Pesa passkey" value={paymentSettings.passkey} onChange={(e) => setPaymentSettings((c) => ({ ...c, passkey: e.target.value }))} /><select className="form-input" value={paymentSettings.environment} onChange={(e) => setPaymentSettings((c) => ({ ...c, environment: e.target.value }))}><option value="production">Production</option><option value="sandbox">Sandbox</option></select></div>}
        {selectedMethod === 'daraja_buygoods' && <div className="mt-4 grid gap-3 sm:grid-cols-2 [&_.form-input]:min-h-11 [&_.form-input]:px-4 [&_.form-input]:py-2"><input className="form-input" placeholder="Consumer key" value={paymentSettings.consumerKey} onChange={(e) => setPaymentSettings((c) => ({ ...c, consumerKey: e.target.value }))} /><input className="form-input" type="password" placeholder="Consumer secret" value={paymentSettings.consumerSecret} onChange={(e) => setPaymentSettings((c) => ({ ...c, consumerSecret: e.target.value }))} /><input className="form-input" type="password" placeholder="M-Pesa passkey" value={paymentSettings.passkey} onChange={(e) => setPaymentSettings((c) => ({ ...c, passkey: e.target.value }))} /><input className="form-input" placeholder="M-Pesa shortcode" value={paymentSettings.shortcode} onChange={(e) => setPaymentSettings((c) => ({ ...c, shortcode: e.target.value }))} /><input className="form-input" value="CustomerBuyGoodsOnline" readOnly /><input className="form-input" placeholder="Till number" value={paymentSettings.tillNumber} onChange={(e) => setPaymentSettings((c) => ({ ...c, tillNumber: e.target.value }))} /><select className="form-input" value={paymentSettings.environment} onChange={(e) => setPaymentSettings((c) => ({ ...c, environment: e.target.value }))}><option value="production">Production</option><option value="sandbox">Sandbox</option></select></div>}
        {selectedMethod === 'till' && <div className="mt-4"><label className="form-label">Till number<input className="form-input min-h-11 px-4 py-2" inputMode="numeric" value={paymentSettings.settlementTillNumber} onChange={(e) => setPaymentSettings((c) => ({ ...c, settlementTillNumber: e.target.value, paynectaTillNumber: e.target.value }))} placeholder="Enter 5–7 digit till number" /></label></div>}
        {selectedMethod === 'bank' && <div className="mt-4 grid gap-3 sm:grid-cols-2"><label className="form-label">Bank<select className="form-input min-h-11 max-h-64 overflow-y-auto px-4 py-2" value={paymentSettings.paynectaBankCode} onChange={(e) => { const bank = paynectaBanks.find((item) => item.code === e.target.value); setPaymentSettings((c) => ({ ...c, paynectaBankCode: bank?.code || '', bankName: bank?.name || c.bankName })); }}><option value="">Select a bank</option>{paynectaBanks.map((bank) => <option key={`${bank.code}-${bank.name}`} value={bank.code}>{bank.name}</option>)}</select></label><label className="form-label">Bank account number<input className="form-input min-h-11 px-4 py-2" value={paymentSettings.bankAccount} onChange={(e) => setPaymentSettings((c) => ({ ...c, bankAccount: e.target.value }))} placeholder="Enter account number" /></label></div>}
        {selectedMethod === 'paybill' && <div className="mt-4 grid gap-3 sm:grid-cols-2"><label className="form-label">Paybill number<input className="form-input min-h-11 px-4 py-2" inputMode="numeric" value={paymentSettings.paynectaPaybillNumber} onChange={(e) => setPaymentSettings((c) => ({ ...c, paynectaPaybillNumber: e.target.value }))} placeholder="Enter Paybill number" /></label><label className="form-label">Account reference<input className="form-input min-h-11 px-4 py-2" value={paymentSettings.paynectaPaybillReference} onChange={(e) => setPaymentSettings((c) => ({ ...c, paynectaPaybillReference: e.target.value }))} placeholder="Enter account reference" /></label></div>}
        {selectedMethod === 'phone' && <div className="mt-4"><label className="form-label">Phone number<input className="form-input min-h-11 px-4 py-2" inputMode="tel" value={paymentSettings.payoutPhone} onChange={(e) => setPaymentSettings((c) => ({ ...c, payoutPhone: e.target.value }))} placeholder="e.g. 0712 345 678" /></label></div>}
        <div className="mt-5 flex justify-end"><button type="button" className="btn-primary" onClick={savePaymentMethods} disabled={savingMethods}>{savingMethods ? 'Saving...' : 'Save payment methods'}</button></div>
      </section></div>}

      {verificationOpen && <div className="fixed inset-0 z-[60] flex items-center justify-center bg-slate-950/50 p-4" role="presentation"><section role="dialog" aria-modal="true" aria-labelledby="payment-verification-title" className="theme-card w-full max-w-md rounded-lg border p-5 shadow-xl">
        <div className="flex items-start justify-between gap-3"><div><h2 id="payment-verification-title" className="page-title text-base">Verify payment changes</h2><p className="page-subtitle mt-1">{passwordFallback ? 'Code delivery failed. Enter your account password to confirm this change.' : 'Enter the verification code sent to your tenant phone or email.'}</p></div><button type="button" className="btn-secondary" onClick={() => setVerificationOpen(false)} aria-label="Close verification dialog"><X size={16} /></button></div>
        <form onSubmit={confirmPaymentMethods}>
          <label className="form-label mt-4">{passwordFallback ? 'Account password' : 'Verification code'}<input autoFocus className="form-input" type={passwordFallback ? 'password' : 'text'} inputMode={passwordFallback ? undefined : 'numeric'} autoComplete={passwordFallback ? 'current-password' : 'one-time-code'} value={verificationCode} onChange={(event) => setVerificationCode(event.target.value)} placeholder={passwordFallback ? 'Enter account password' : 'Enter verification code'} /></label>
          <div className="mt-5 flex justify-end gap-2"><button type="button" className="btn-secondary" onClick={() => setVerificationOpen(false)} disabled={savingMethods}>Cancel</button><button type="submit" className="btn-primary" disabled={savingMethods}>{savingMethods ? 'Verifying...' : 'Verify and save'}</button></div>
        </form>
      </section></div>}

      <section className="border-b border-slate-200">
        <div className="flex gap-6">
          {[
            ['checked', 'Checked payments', CheckCheck],
            ['unchecked', 'Unchecked payments', X],
          ].map(([key, label, Icon]) => (
            <button key={key} type="button" className={`inline-flex h-10 items-center gap-2 border-b-2 text-xs font-medium ${tab === key ? 'border-[var(--app-accent)] text-[var(--app-accent)]' : 'border-transparent text-slate-500'}`} onClick={() => setTab(key)}>
              <Icon size={15} />
              {label}
            </button>
          ))}
        </div>
      </section>

      <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="flex justify-end border-b border-slate-200 p-3">
          <label className="relative block w-full max-w-xs">
            
            <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
            <input className="form-input mt-0 h-9 pl-9" placeholder="Search" value={query} onChange={(event) => setQuery(event.target.value)} />
          </label>
        </div>

        <div className="overflow-x-auto">
          <table className="min-w-[860px] w-full">
            <thead className="bg-slate-50 text-left text-xs font-semibold text-black">
              <tr>
                <th className="w-12 px-5 py-4"><input type="checkbox" className="h-4 w-4 rounded border-slate-300" /></th>
                {['User', 'Phone', 'Receipt No.', 'Amount', 'Checked', 'Paid At'].map((heading) => (
                  <th key={heading} className="px-5 py-4">
                    <span className="inline-flex items-center gap-1">{heading}<ChevronDown size={15} className="text-slate-400" /></span>
                  </th>
                ))}
                <th className="px-5 py-4" />
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 text-xs text-black">
              {loading ? (
                <tr><td className="px-5 py-10 text-center text-slate-500" colSpan="8">Loading payments...</td></tr>
              ) : rows.length === 0 ? (
                <tr><td className="px-5 py-10 text-center text-slate-500" colSpan="8">No payments found.</td></tr>
              ) : pagedRows.map((payment) => (
                <tr key={payment.id}>
                  <td className="px-5 py-4"><input type="checkbox" className="h-4 w-4 rounded border-slate-300" /></td>
                  <td className="px-5 py-4 font-bold" style={{ color: 'var(--app-accent)' }}>{payment.customer_name || payment.access_username || '-'}</td>
                  <td className="px-5 py-4">{payment.phone || '-'}</td>
                  <td className="px-5 py-4">{payment.payment_code || payment.daraja_receipt_number || '-'}</td>
                  <td className="px-5 py-4">{formatKES(payment.amount)}</td>
                  <td className="px-5 py-4"><span className="rounded-md border border-emerald-200 bg-emerald-50 px-2 py-1 text-[10px] text-emerald-700">{payment.status === 'success' ? 'Yes' : 'No'}</span></td>
                  <td className="px-5 py-4">{formatDate(payment.paid_at || payment.created_at || payment.initiated_at)}</td>
                  <td className="px-5 py-4 text-right" style={{ color: 'var(--app-accent)' }}><MoreVertical size={16} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Pagination page={page} pageSize={pageSize} total={rows.length} label="payments" onPageChange={setPage} />
      </section>

      {modalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4">
          <form className="w-full max-w-lg rounded-lg bg-white p-5 shadow-xl" onSubmit={savePayment}>
            <h2 className="text-base font-semibold text-black">Record Payment</h2>
            <div className="mt-4 grid gap-3 sm:grid-cols-2">
              <label className="text-xs font-semibold text-slate-600">User<input className="form-input" value={draft.customer_name} onChange={(event) => setDraft((current) => ({ ...current, customer_name: event.target.value }))} required /></label>
              <label className="text-xs font-semibold text-slate-600">Phone<input className="form-input" value={draft.phone} onChange={(event) => setDraft((current) => ({ ...current, phone: event.target.value }))} /></label>
              <label className="text-xs font-semibold text-slate-600">Receipt No.<input className="form-input" value={draft.payment_code} onChange={(event) => setDraft((current) => ({ ...current, payment_code: event.target.value }))} /></label>
              <label className="text-xs font-semibold text-slate-600">Amount<input className="form-input" type="number" value={draft.amount} onChange={(event) => setDraft((current) => ({ ...current, amount: event.target.value }))} required /></label>
              <label className="text-xs font-semibold text-slate-600">Paid At<input className="form-input" type="datetime-local" value={draft.paid_at} onChange={(event) => setDraft((current) => ({ ...current, paid_at: event.target.value }))} /></label>
              <label className="text-xs font-semibold text-slate-600">Status<select className="form-input" value={draft.status} onChange={(event) => setDraft((current) => ({ ...current, status: event.target.value }))}><option value="success">Checked</option><option value="pending">Unchecked</option><option value="failed">Failed</option></select></label>
            </div>
            <div className="mt-5 flex justify-end gap-2">
              <button type="button" className="btn-secondary" onClick={() => setModalOpen(false)}>Cancel</button>
              <button type="submit" className="btn-primary">
                <Plus size={14} />
                Save Payment
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
