const LABELS = { synced: ['Synced', 'good'], syncing: ['Syncing', 'busy'], connecting: ['Finding peers', 'busy'], starting: ['Starting', 'busy'], error: ['Stopped', 'bad'] };

function show(s) {
	const [label, tone] = LABELS[s.state];
	set('pill', label);
	$('pill').dataset.tone = tone;
	set('version', `zecnerod ${s.version || ''}`);
	const known = s.blocks !== undefined;
	set('percent', known ? (s.state === 'synced' ? '100%' : `${(Math.floor(s.progress * 1000) / 10).toFixed(1)}%`) : '–');
	$('bar').style.width = `${known ? s.progress * 100 : 0}%`;
	set('message', s.state === 'syncing' ? `${s.message} Block ${number(s.blocks)} of about ${number(s.estimatedHeight)}.` : s.message);
	set('network', s.network);
	set('uptime', s.startedAt ? duration(Date.now() / 1000 - s.startedAt) : '–');
	set('miner', s.minerAddress || 'not set');
	if (!known) return;

	set('height', number(s.blocks));
	set('tip', ago(s.tipTime));
	set('peers', s.peers.length);
	set('peers-in', `${s.peers.filter((p) => p.inbound).length} incoming`);
	for (const [id, value, unit] of [['rate', s.networkHashrate, 'H/s'], ['size', s.sizeOnDisk, 'B']]) {
		const [text, name] = si(value, unit);
		set(id, text);
		set(`${id}-unit`, name);
	}
	set('difficulty', si(s.difficulty, '').join(''));
	set('mempool', number(s.mempool ?? 0));
	set('peer-count', s.peers.length || '');
	fillTable('peer-rows', s.peers.map((p) => ({ cells: [p.address, p.inbound ? 'Incoming' : 'Outgoing', p.version || '–',
		[p.ping ? `${Math.round(p.ping * 1000)} ms` : '–', 'num']] })), 'No peers yet');

	// Each zecnerod release stops by itself at a set height, so the network keeps up to date.
	const ends = s.state === 'synced' ? s.supportEndsIn : null;
	$('support').hidden = ends === null || ends === undefined || ends > 45 * 86400;
	if (!$('support').hidden) {
		set('support', ends > 0
			? `This zecnerod release stops working in about ${duration(ends)} (block ${number(s.supportEndsHeight)}). Update the app before then.`
			: 'This zecnerod release is past its end of support. Update the app.');
	}
}

async function connection() {
	const c = await getJson('api/connect');
	set('rpc-port', c.rpcPort);
	set('rpc-user', c.rpcUser);
	set('p2p-port', c.p2pPort);
	set('wallet-port', c.rpcPort);
	$('rpc-pass').dataset.value = c.rpcPass;
	const cookie = (pass) => `(umask 077; echo '${c.rpcUser}:${pass}' > ~/zecnero-umbrel.cookie); echo ~/zecnero-umbrel.cookie`;
	$('cookie-command').dataset.value = cookie(c.rpcPass);
	$('cookie-line').dataset.value = `${c.rpcUser}:${c.rpcPass}`;
	// the address this page was opened with works from this computer; umbrel.local may not
	const host = location.hostname || c.host;
	set('rpc-host', host);
	const user = $('ssh-user');
	user.value = localStorage.getItem('sshUser') || 'umbrel';
	const tunnel = () => {
		const name = /^[A-Za-z0-9._-]+$/.test(user.value.trim()) ? user.value.trim() : 'umbrel';
		localStorage.setItem('sshUser', name);
		set('tunnel-command', `ssh -N -L ${c.rpcPort}:127.0.0.1:${c.rpcPort} ${name}@${host}`);
	};
	user.oninput = tunnel;
	tunnel();
	const reveal = (on) => {
		set('rpc-pass', on ? c.rpcPass : '••••••••');
		set('cookie-command', cookie(on ? c.rpcPass : '••••••••'));
		set('cookie-line', `${c.rpcUser}:${on ? c.rpcPass : '••••••••'}`);
		set('reveal', on ? 'Hide' : 'Show');
		$('reveal').setAttribute('aria-pressed', on);
	};
	$('reveal').onclick = () => reveal($('reveal').getAttribute('aria-pressed') !== 'true');
	reveal(false);
}

let connected = false;
every(3, async () => {
	try {
		if (!connected) { await connection(); connected = true; }
		show(await getJson('api/status'));
		$('offline').hidden = true;
	} catch {
		$('offline').hidden = false;
	}
});
followLog();
