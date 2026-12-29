import {
  ArrowRight,
  CheckCircle2,
  Clipboard,
  EthernetPort,
  PlugZap,
  RefreshCw,
  Router,
  Wifi,
} from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import toast from 'react-hot-toast';
import api from '../api/axios';
import { openBearerWebSocket } from '../utils/realtime';

function portLabel(name) {
  return String(name || '')
    .replace(/^ether\s*(\d+)$/i, 'Ether $1')
    .replace(/^ether(\d+)$/i, 'Ether $1')
    .replace(/^wlan\s*(\d+)$/i, 'Wlan $1')
    .replace(/^wlan(\d+)$/i, 'Wlan $1')
    .replace(/^wifi\s*(\d+)$/i, 'Wifi $1')
    .replace(/^wifi(\d+)$/i, 'Wifi $1');
}

function serviceLabel(service) {
  if (service === 'pppoe') return 'PPPoE';
  if (service === 'hotspot') return 'Hotspot';
  if (service === 'both') return 'PPPoE + Hotspot';
  return String(service || '').toUpperCase();
}

export default function MikrotikSettings() {
  const [provisioningState, setProvisioningState] = useState(null);
  const [loading, setLoading] = useState(true);
  const [provision, setProvision] = useState(null);
  const [routerStatus, setRouterStatus] = useState(null);
  const [routerStatusError, setRouterStatusError] = useState('');
  const [migrationSummary, setMigrationSummary] = useState(null);
  const [pullingStatus, setPullingStatus] = useState(false);
  const [assigning, setAssigning] = useState(false);
  const [assignmentProgress, setAssignmentProgress] = useState('');
  const [activeStep, setActiveStep] = useState('link');
  const [selectedServices, setSelectedServices] = useState(['hotspot']);
  const [selectedPorts, setSelectedPorts] = useState([]);
  const [routerName, setRouterName] = useState('');
  const [migrationMode, setMigrationMode] = useState(false);
  const [routerRealtimeTick, setRouterRealtimeTick] = useState(0);
  const provisionRequestRef = useRef({ key: '', promise: null, data: null });
  const routerStatusRequestRef = useRef(null);
  const inventoryRefreshTimerRef = useRef(null);

  const configured = useMemo(
    () => Boolean(
      provisioningState?.lastSeenAt
      || provisioningState?.status === 'completed'
      || provisioningState?.status === 'script_downloaded',
    ),
    [provisioningState],
  );

  const isReprovisioning = useMemo(() => new URLSearchParams(window.location.search).get('reprovision') === '1', []);
  const isAddingRouter = useMemo(() => new URLSearchParams(window.location.search).get('add') === '1', []);
  const requestedRouterId = useMemo(() => new URLSearchParams(window.location.search).get('router_id') || '', []);
  const showProvisioning = !configured || isReprovisioning || isAddingRouter;

  const selectedService = useMemo(() => {
    if (selectedServices.includes('pppoe') && selectedServices.includes('hotspot')) return 'both';
    return selectedServices[0] || '';
  }, [selectedServices]);
  const selectablePorts = (routerStatus?.interfaces || [])
    .filter((item) => item.customer_assignable !== false)
    .map((item) => item.name);
  const allSelectablePortsSelected = selectablePorts.length > 0
    && selectablePorts.every((portName) => selectedPorts.includes(portName));

  const pullRouterStatus = (options = {}) => {
    // The status endpoint returns a complete interface inventory.  Coalesce
    // all callers (Next, websocket updates, and initial loading) onto one
    // promise so an older response can never paint a partial/stale grid over
    // the completed inventory.
    if (routerStatusRequestRef.current) return routerStatusRequestRef.current;
    setPullingStatus(true);
    const request = api.get('/router/status')
      .then(({ data }) => {
        // Set the entire inventory in one state update.  Ports therefore
        // appear together only after the binary API request has completed.
        setRouterStatus(data);
        setRouterStatusError('');
        if (data.refresh_queued && (options.retryCount || 0) < 30) {
          window.clearTimeout(inventoryRefreshTimerRef.current);
          inventoryRefreshTimerRef.current = window.setTimeout(() => {
            pullRouterStatus({ silent: true, retryCount: (options.retryCount || 0) + 1 });
          }, 2000);
        }
        if (!options.silent) {
          const fromSnapshot = data.source === 'provisioning_snapshot' || data.source === 'provisioning_seen';
          toast.success(fromSnapshot ? 'Loaded router provisioning state' : 'Router status pulled');
        }
        return data;
      })
      .catch((error) => {
        const message = error.response?.data?.message || 'Failed to pull physical ports from the router';
        setRouterStatusError(message);
        if (!options.silent) {
          toast.error(message);
        }
        return null;
      })
      .finally(() => {
        if (routerStatusRequestRef.current === request) {
          routerStatusRequestRef.current = null;
          setPullingStatus(false);
        }
      });
    routerStatusRequestRef.current = request;
    return request;
  };

  async function loadConfig() {
    setLoading(true);
    try {
      const { data } = await api.get('/settings/mikrotik');
      if (isAddingRouter) {
        // Adding a router is an isolated provisioning session. Do not expose
        // the previously linked router's snapshot or status in this screen.
        setProvisioningState({ status: '', provisionedAt: '', lastSeenAt: '', lastSeenIp: '', identity: '', version: '', board: '' });
        setRouterStatus(null);
        setMigrationSummary(null);
        setRouterName('');
        setActiveStep('link');
        return;
      }
      const nextProvisioningState = {
        status: data.mikrotik_provisioning_status || '',
        provisionedAt: data.mikrotik_provisioned_at || '',
        lastSeenAt: data.mikrotik_last_seen_at || '',
        lastSeenIp: data.mikrotik_last_seen_ip || '',
        identity: data.mikrotik_detected_identity || '',
        version: data.mikrotik_detected_version || '',
        board: data.mikrotik_detected_board || '',
      };
      setMigrationSummary(data.mikrotik_migration_import_summary || null);
      setRouterName(data.mikrotik_name || data.router_name || data.mikrotik_detected_identity || '');
      setProvisioningState({
        ...nextProvisioningState,
      });
      const nextConfigured = Boolean(
        nextProvisioningState.lastSeenAt
        || nextProvisioningState.status === 'completed'
        || nextProvisioningState.status === 'script_downloaded',
      );
      setActiveStep((current) => {
        if (current === 'configure') return current;
        return nextConfigured && !isReprovisioning ? 'configure' : 'link';
      });
      if (!isAddingRouter && (data.mikrotik_last_seen_at || data.mikrotik_provisioning_status === 'completed')) {
        pullRouterStatus({ silent: true });
      }
    } catch (error) {
      toast.error(error.response?.data?.message || 'Failed to load MikroTik settings');
    } finally {
      setLoading(false);
    }
  }

  async function loadProvisionCommand({ prepare = false } = {}) {
    const params = new URLSearchParams();
    if (isAddingRouter) params.set('fresh', '1');
    if (requestedRouterId) params.set('router_id', requestedRouterId);
    if (migrationMode) params.set('migrate', '1');
    if (prepare) params.set('prepare', '1');
    const name = routerName.trim();
    if (name) params.set('name', name);
    const query = params.toString();
    const requestKey = query || 'default';
    const previous = provisionRequestRef.current;
    if (previous.key === requestKey) {
      if (previous.data) {
        setProvision(previous.data);
        return previous.data;
      }
      if (previous.promise) return previous.promise;
    }

    const request = api.get(`/router/provision-command${query ? `?${query}` : ''}`)
      .then(({ data }) => {
        provisionRequestRef.current = { key: requestKey, promise: null, data };
        setProvision(data);
        return data;
      })
      .catch((error) => {
        if (provisionRequestRef.current.key === requestKey) {
          provisionRequestRef.current = { key: '', promise: null, data: null };
          toast.error(error.response?.data?.message || 'Failed to create provisioning command');
        }
        return null;
      });
    provisionRequestRef.current = { key: requestKey, promise: request, data: null };
    try {
      return await request;
    } catch {
      return null;
    }
  }

  useEffect(() => {
    loadConfig();
  }, []);

  useEffect(() => {
    if (!loading && showProvisioning) loadProvisionCommand({ prepare: true });
  }, [loading, showProvisioning, requestedRouterId]);

  useEffect(() => {
    const token = localStorage.getItem('billing_saas_token');
    return openBearerWebSocket('/ws/tenant/realtime/', token, (event) => {
      if (!String(event.type || '').startsWith('router.')) return;
      if (event.type === 'router.command.delivered') setAssignmentProgress('Router received the bridge command…');
      if (event.type === 'router.command.applied') setAssignmentProgress('Router applied the bridge command. Confirming…');
      setRouterRealtimeTick((value) => value + 1);
    });
  }, []);

  useEffect(() => {
    if (activeStep === 'configure') pullRouterStatus({ silent: true });
  }, [routerRealtimeTick]);

  useEffect(() => {
    if (!loading && showProvisioning) loadProvisionCommand({ prepare: true });
  }, [migrationMode]);

  useEffect(() => () => window.clearTimeout(inventoryRefreshTimerRef.current), []);

  const copy = async (value, label) => {
    try {
      await navigator.clipboard.writeText(value || '');
      toast.success(`${label} copied`);
    } catch {
      toast.error('Copy failed');
    }
  };

  const goToConfiguration = async () => {
    // Switch views immediately and deliberately clear the previous snapshot.
    // The centered spinner remains visible until the single shared promise
    // has received the complete interface inventory.
    setActiveStep('configure');
    setRouterStatus(null);
    setSelectedPorts([]);
    const data = await pullRouterStatus();
    if (!data) setRouterStatus(null);
  };

  const togglePort = (portName) => {
    const port = (routerStatus?.interfaces || []).find((item) => item.name === portName);
    if (port && port.customer_assignable === false) {
      toast.error(`${portLabel(portName)} is the WAN/uplink port. Choose a customer LAN port.`);
      return;
    }
    setSelectedPorts((current) => (
      current.includes(portName)
        ? current.filter((name) => name !== portName)
        : [...current, portName]
    ));
  };

  const toggleService = (service) => {
    setSelectedServices((current) => {
      if (current.includes(service)) {
        return current.length === 1 ? current : current.filter((item) => item !== service);
      }
      const order = ['pppoe', 'hotspot'];
      return [...current, service].sort((a, b) => order.indexOf(a) - order.indexOf(b));
    });
  };

  const toggleAllPorts = () => {
    setSelectedPorts((current) => (
      allSelectablePortsSelected
        ? current.filter((portName) => !selectablePorts.includes(portName))
        : [...new Set([...current, ...selectablePorts])]
    ));
  };

  const waitForPortAssignments = async (portNames) => {
    // The router-side agent polls every 30 seconds. Keep the action visibly
    // in progress and resolve its promise as soon as the acknowledgement is
    // reflected in status instead of making the operator refresh manually.
    const maxAttempts = 12;
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      setAssignmentProgress(
        attempt === 0
          ? 'Waiting for the router to confirm…'
          : `Waiting for router confirmation… (${Math.min(attempt * 3, 36)}s)`,
      );
      const status = await pullRouterStatus({ silent: true });
      const assignments = status?.assignments || {};
      const unconfirmed = portNames.filter((portName) => {
        const assignment = assignments[portName];
        return !assignment || ['queued', 'delivered'].includes(assignment.status);
      });
      const failed = portNames.filter((portName) => assignments[portName]?.status === 'failed');
      if (failed.length > 0 || unconfirmed.length === 0) {
        return { confirmed: unconfirmed.length === 0, failed };
      }
      await new Promise((resolve) => window.setTimeout(resolve, 3000));
    }
    return { confirmed: false, failed: [] };
  };

  const assignPorts = async () => {
    if (!selectedService) {
      toast.error('Select PPPoE, Hotspot, or both');
      return;
    }
    if (selectedPorts.length === 0) {
      toast.error('Select at least one router port');
      return;
    }
    setAssigning(true);
    setAssignmentProgress('Contacting router…');
    const profile = selectedService === 'hotspot' ? 'billing-saas-captive' : 'default';
    try {
      let data;
      try {
        ({ data } = await api.post('/router/ports', {
          interfaces: selectedPorts,
          service_type: selectedService,
          profile,
        }));
      } catch (error) {
        data = error.response?.data;
        if (!data?.results) throw error;
      }
      const failedPorts = (data.results || [])
        .filter((item) => !item.success)
        .map((item) => item.interface);
      const assignedCount = selectedPorts.length - failedPorts.length;
      setSelectedPorts(failedPorts);
      if (assignedCount > 0) {
        const queued = Boolean(data.queued) || (data.results || []).some((item) => item.queued);
        if (queued) {
          const pendingPorts = selectedPorts.filter((portName) => !failedPorts.includes(portName));
          const outcome = await waitForPortAssignments(pendingPorts);
          if (outcome.confirmed) {
            toast.success(`${assignedCount} port${assignedCount === 1 ? '' : 's'} confirmed on the router`);
          } else if (outcome.failed.length > 0) {
            toast.error(`Router could not confirm ${outcome.failed.map(portLabel).join(', ')}. Check the router log and retry.`);
            setSelectedPorts((current) => [...new Set([...current, ...outcome.failed])]);
          } else {
            toast('The router has not acknowledged the assignment yet. It will continue automatically on its next poll.');
          }
        } else {
          toast.success(`${assignedCount} port${assignedCount === 1 ? '' : 's'} assigned to ${serviceLabel(selectedService)}`);
          await pullRouterStatus({ silent: true });
        }
      }
      if (failedPorts.length > 0) {
        toast.error(`Could not assign ${failedPorts.map(portLabel).join(', ')}. They remain selected so you can retry.`);
      }
    } catch (error) {
      toast.error(error.response?.data?.message || 'Could not assign the selected ports');
    } finally {
      setAssigning(false);
      setAssignmentProgress('');
    }
  };

  if (loading) {
    return (
      <p className="inline-flex items-center gap-2 text-sm font-medium text-slate-600" role="status" aria-live="polite">
        <RefreshCw className="h-4 w-4 animate-spin text-[var(--app-accent)]" aria-hidden="true" />
        Pulling MikroTik configuration and router ports…
      </p>
    );
  }

  return (
    <div className="space-y-3 text-[13px] font-normal tracking-[0.005em]">
      {migrationSummary && Object.keys(migrationSummary).length > 0 && (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-950">
          <p className="font-semibold">{migrationSummary.error ? 'Router migration import failed' : 'Router migration imported into Customers'}</p>
          <p className="mt-1 text-xs">
            {migrationSummary.error
              ? migrationSummary.error
              : (migrationSummary.created || 0) + ' new, ' + (migrationSummary.updated || 0) + ' updated'
                + (migrationSummary.skipped ? ', ' + migrationSummary.skipped + ' skipped because a readable username/password was unavailable' : '')
                + (migrationSummary.conflicts ? ', ' + migrationSummary.conflicts + ' username conflicts to review' : '') + '.'}
          </p>
        </div>
      )}
      {showProvisioning && (
        <section id="link-mikrotik" className={`surface-card p-3 sm:p-4 ${activeStep === 'link' ? '' : 'hidden'}`}>
          <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <h1 className="page-title">{isAddingRouter ? 'Add another MikroTik device' : 'Link MikroTik Device'}</h1>
            </div>
          </div>
          <div className="flex justify-end">
            <button type="button" className="btn-secondary" onClick={() => loadProvisionCommand({ prepare: true })}>
              <RefreshCw size={16} />
              New Command
            </button>
          </div>
          <div className="mt-3 grid gap-2 rounded-lg border border-[var(--app-border)] bg-[var(--app-panel-muted)] p-3">
            <label className="block">
              <span className="form-label">MikroTik name</span>
              <input
                className="form-input theme-input"
                value={routerName}
                onChange={(event) => setRouterName(event.target.value)}
                placeholder="Main office router"
              />
            </label>
          </div>
          <label className="mt-3 flex cursor-pointer items-start gap-3 rounded-lg border border-[var(--app-border)] bg-[var(--app-panel-muted)] p-3">
            <input
              type="checkbox"
              className="mt-1 h-4 w-4 rounded border-slate-300 text-[var(--app-accent)] focus:ring-[var(--app-accent)]"
              checked={migrationMode}
              onChange={(event) => setMigrationMode(event.target.checked)}
            />
            <span>
              <span className="block text-sm font-normal text-[var(--app-text)]">Migrate existing router data</span>
              <span className="mt-0.5 block text-xs text-[var(--app-muted)]">Capture PPPoE and Hotspot accounts, profiles, simple queue limits, and active sessions before provisioning.</span>
            </span>
          </label>
          <div className="mt-3 overflow-hidden rounded-lg border border-[var(--app-border)] bg-[var(--app-panel)] text-[var(--app-text)]">
            <div className="grid gap-2 px-3 pt-3 sm:grid-cols-[1fr_auto] sm:items-center">
              <span className="text-xs font-medium uppercase tracking-wide text-[var(--app-muted)]">{provision?.mode === 'migration' ? 'Migration export command' : 'Router terminal'}</span>
              <button type="button" className="btn-secondary justify-center sm:w-auto" onClick={() => copy(provision?.command, 'Command')} disabled={!provision?.command}>
                <Clipboard size={15} />
                Copy
              </button>
            </div>
            <textarea
              className="theme-input mx-3 mb-3 mt-2 block h-28 w-[calc(100%-1.5rem)] resize-none rounded-md border border-[var(--app-border)] p-3 font-mono text-xs leading-5 outline-none"
              readOnly
              spellCheck="false"
              value={provision?.command || 'Generating command...'}
              onFocus={(event) => event.target.select()}
            />
            {provision?.mode === 'migration' && (
              <p className="px-3 pb-3 text-xs font-normal text-[var(--app-muted)]">The router sends its existing accounts to Expressnet. Credentials with readable passwords are added to Customers; turn this off to provision the router.</p>
            )}
            <div className="grid gap-2 border-t border-[var(--app-border)] bg-[var(--app-panel-muted)] px-3 py-2 sm:grid-cols-[1fr_auto] sm:items-center">
              <div className="min-w-0">
                <p className="text-xs font-normal leading-5 text-[var(--app-text)]">If needed, switch the device to advanced mode:</p>
                <pre className="theme-input mt-2 overflow-auto whitespace-pre-wrap break-all rounded-md border border-[var(--app-border)] px-3 py-2 font-mono text-xs leading-5">/system/device-mode/update mode=advanced</pre>
              </div>
              <button type="button" className="btn-secondary justify-center sm:w-auto" onClick={() => copy('/system/device-mode/update mode=advanced', 'Advanced mode command')}>
                <Clipboard size={15} />
                Copy
              </button>
            </div>
          </div>
          <div className="mt-3 flex justify-end">
            <button type="button" className="btn-primary" onClick={goToConfiguration} disabled={pullingStatus}>
              {pullingStatus && <RefreshCw className="h-4 w-4 animate-spin" aria-hidden="true" />}
              {pullingStatus ? 'Pulling live config...' : 'Next'}
              <ArrowRight size={16} />
            </button>
          </div>
        </section>
      )}

      {(!showProvisioning || activeStep === 'configure') && (
      <section className="rounded-[10px] border-1 border-slate-300 bg-white p-4 sm:p-8">
        <div className="mb-5 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-bold text-slate-950">Router configurations</h2>
            <p className="mt-1 text-sm text-slate-600">Select any number of customer ports, choose a service, then assign them together. PPPoE + Hotspot applies both services to each selected port.</p>
          </div>
        </div>

        {routerStatus ? (
          <div className="space-y-5">
            {(routerStatus.source === 'provisioning_snapshot' || routerStatus.source === 'provisioning_seen') && (
              <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                {routerStatus.message || 'Showing the last config pushed by the router during provisioning.'}
              </div>
            )}

            <div className="rounded-[10px] border border-slate-300 shadow-2xs bodder-white bg-white p-4 sm:p-6">
              <div className="grid gap-4 sm:grid-cols-2">
                {[
                  ['pppoe', PlugZap, 'PPPoE'],
                  ['hotspot', Wifi, 'Hotspot'],
                ].map(([key, Icon, label]) => {
                  const active = selectedServices.includes(key);
                  return (
                    <label
                      key={key}
                      className="flex h-12 cursor-pointer items-center rounded-full border border-slate-400 bg-white px-4 text-sm font-semibold text-slate-700 transition hover:border-[var(--app-accent)]"
                      style={active ? { borderColor: 'var(--app-accent)', background: 'var(--app-accent-muted)', color: 'var(--app-text)' } : undefined}
                    >
                      <input
                        className="sr-only"
                        type="checkbox"
                        checked={active}
                        onChange={() => toggleService(key)}
                      />
                      <span
                        className="mr-4 flex h-7 w-7 items-center justify-center rounded-full border-2"
                        style={active ? { borderColor: 'var(--app-accent)', background: 'var(--app-accent)', color: 'var(--app-accent-contrast)' } : { borderColor: 'var(--app-accent)', background: 'var(--app-panel)', color: 'var(--app-accent)' }}
                      >
                        <Icon size={15} />
                      </span>
                      <span className="flex-1 text-center">{label}</span>
                    </label>
                  );
                })}
              </div>

              <div className="mt-6 flex items-center justify-between gap-3">
                <p className="text-sm font-semibold text-slate-700">Select customer ports{selectedPorts.length ? ` (${selectedPorts.length} selected)` : ''}</p>
                <button type="button" className="btn-secondary" onClick={toggleAllPorts} disabled={selectablePorts.length === 0}>
                  {allSelectablePortsSelected ? 'Clear selection' : 'Select all'}
                </button>
              </div>
              <div className="mt-3 grid gap-4 sm:grid-cols-2">
                {(routerStatus.interfaces || []).map((item) => {
                  const selected = selectedPorts.includes(item.name);
                  const assignment = routerStatus.assignments?.[item.name];
                  // An applied command acknowledgement is authoritative. The
                  // next router inventory snapshot can lag behind it, so do
                  // not make the assigned label disappear while it catches up.
                  const assigned = assignment?.status === 'applied' ? assignment : null;
                  const pendingAssignment = ['queued', 'delivered'].includes(assignment?.status) && !assigned;
                  const blocked = item.customer_assignable === false;
                  return (
                    <button
                      key={item.id || item.name}
                      type="button"
                      className={`min-h-16 rounded-[20px] border border-slate-400 bg-white px-4 py-3 text-sm font-semibold text-slate-700 transition hover:border-[var(--app-accent)] disabled:cursor-not-allowed disabled:opacity-50 ${assigned ? 'ring-2 ring-[var(--app-focus-ring)]' : ''}`}
                      style={selected ? { borderColor: 'var(--app-accent)', background: 'var(--app-accent)', color: 'var(--app-accent-contrast)' } : assigned ? { borderColor: 'var(--app-accent)', background: 'var(--app-accent-muted)' } : undefined}
                      onClick={() => togglePort(item.name)}
                      disabled={blocked}
                      title={blocked ? `${portLabel(item.name)} is ${item.assignment_warning || 'not assignable'}` : assigned ? `${portLabel(item.name)} assigned to ${serviceLabel(assigned.service_type)}` : pendingAssignment ? `${portLabel(item.name)} assignment is pending router confirmation` : portLabel(item.name)}
                      aria-pressed={selected}
                    >
                      <span className="flex items-center justify-center gap-2">
                        <EthernetPort size={18} />
                        {portLabel(item.name)}{blocked ? ' - WAN' : ''}
                      </span>
                      {selected && (
                        <span className="mt-1 block text-[11px] font-bold uppercase">
                          Selected
                        </span>
                      )}
                      {assigned && (
                        <span className="mt-1 block text-[11px] font-bold uppercase text-[var(--app-accent)]">
                          {serviceLabel(assigned.service_type)} assigned
                        </span>
                      )}
                      {pendingAssignment && (
                        <span className="mt-1 block text-[11px] font-bold uppercase text-amber-600">
                          Pending confirmation
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>

              {(routerStatus.interfaces || []).length === 0 && (
                <div className="mt-6 rounded-2xl border border-dashed border-slate-300 p-6 text-center text-sm text-slate-500">
                  {pullingStatus ? (
                    <span className="inline-flex items-center gap-2" role="status" aria-live="polite">
                      <RefreshCw className="h-4 w-4 animate-spin text-[var(--app-accent)]" aria-hidden="true" />
                      Pulling physical ports from the router…
                    </span>
                  ) : routerStatusError ? (
                    <div className="space-y-3" role="alert">
                      <p>{routerStatusError}</p>
                      <button type="button" className="btn-secondary" onClick={() => pullRouterStatus()}>
                        Retry live port discovery
                      </button>
                    </div>
                  ) : (
                    'No assignable physical ports were returned by the router.'
                  )}
                </div>
              )}

              <div className="mt-6 flex justify-end">
                <button type="button" className="flex h-11 min-w-56 items-center justify-center gap-2 rounded-full border border-slate-400 bg-white px-6 text-sm font-semibold text-slate-800 transition hover:border-[var(--app-accent)] hover:text-[var(--app-accent)] disabled:cursor-not-allowed disabled:opacity-50" onClick={assignPorts} disabled={assigning || selectedPorts.length === 0}>
                  {assigning && <RefreshCw className="h-4 w-4 animate-spin" aria-hidden="true" />}
                  {assigning ? (assignmentProgress || 'Assigning…') : `Assign ${serviceLabel(selectedService)} to selected ports`}
                </button>
              </div>
            </div>
          </div>
        ) : (
          <div className="flex min-h-72 items-center justify-center rounded-3xl border border-slate-300 bg-white p-8 text-center">
            {pullingStatus ? (
              <div className="flex flex-col items-center gap-3" role="status" aria-live="polite">
                <RefreshCw className="h-9 w-9 animate-spin text-[var(--app-accent)]" aria-hidden="true" />
                <div>
                  <p className="text-sm font-semibold text-slate-800">Pulling customer ports from the router…</p>
                  <p className="mt-1 text-xs text-slate-500">This normally takes a few seconds.</p>
                </div>
              </div>
            ) : (
              <p className="text-sm font-semibold text-slate-700">Live router configuration was not available yet. Return to the link step and try again after the router has reported in.</p>
            )}
          </div>
        )}
      </section>
      )}
    </div>
  );
}
