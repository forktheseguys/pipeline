// Body of a Pi Roam code mode script: runs the pipeline CLI and answers its worker requests with Roam subagents.
// args: { runner, repo, bridge, fullAccess?, argv }           one CLI command
//       { runner, repo, bridge, fullAccess?, watch, minutes } ticks run `watch` until it ends or `minutes` pass
//       { runner, repo, bridge, retire: true }              retires every worker no run needs
const agents = (name) => tools["pi__subagents__tools__" + name];
const q = (s) => "'" + String(s).replaceAll("'", "'\\''") + "'";
const sh = async (command, timeout) => (await tools.bash({ command, ...(timeout ? { timeout } : {}) })).output;
const dir = (await sh(`mkdir -p ${q(args.bridge)} && mktemp -d ${q(args.bridge + "/XXXXXXXX")}`)).trim();
const messages = [];

const providers = await tools.pi__providers__model_provider__models({});
const find = async (name) => {
	const worker = (await agents("list")({ archived: true })).agents.find((a) => a.name === name);
	if (worker === undefined) throw new Error("no such worker: " + name);
	return worker;
};
const ops = {
	models: async () =>
		Object.fromEntries(providers.map((p) => [p.providerName, { models: p.models.map((m) => m.model) }])),
	spawn: async ({ name, title, provider, model, thinking, folder, task }) => {
		const from = providers.find((p) => p.providerName === provider);
		if (from === undefined) throw new Error("no provider " + provider);
		// Only file and shell tools: workers never reach Roam's own places, plugins or settings.
		return await agents("spawn")({
			name, task: title + "\n\n" + task, model: { provider: from.provider, model, thinking },
			location: { folder }, tools: ["read", "write", "edit", "bash"],
		});
	},
	show: async ({ name }) => {
		const { state, model } = await find(name);
		return {
			name, state,
			model: model && { ...model, provider: providers.find((p) => p.provider === model.provider)?.providerName },
			...(state === "failed" ? { text: (await agents("answer")({ name })).text } : {}),
		};
	},
	stop: async ({ name }) => {
		if ((await find(name)).state === "working") await agents("stop")({ name });
		return {};
	},
	tell: async ({ name, message }) => {
		if (name === "main") messages.push(message); // the agent running this script
		else await agents("send")({ to: name, message });
		return {};
	},
};

let count = 0;
async function cli(argv) {
	const done = `${dir}/done-${count++}`;
	const env = [`PIPELINE_ROAM_BRIDGE=${q(dir)}`, "BB_THREAD_ID=main",
		...(args.fullAccess ? [`BB_PIPELINE_FULL_ACCESS_ROOT=${q(args.repo)}`] : [])];
	const running = tools.bash({
		command: `env -u BB_PROJECT_ID ${env.join(" ")} python3 ${q(args.runner)} --repo ${q(args.repo)} ` +
			`${argv.map(q).join(" ")}; code=$?; touch ${q(done)}; exit $code`,
	}).then((r) => ({ code: r.exitCode, output: r.output }), async (error) => {
		await sh(`touch ${q(done)}`);
		return { code: 1, output: String(error) };
	});
	for (;;) {
		// Taking a request renames it, so a caller that gave up knows whether it ran.
		const out = await sh(`cd ${q(dir)}; for i in $(seq 100); do for f in req-*.json; do ` +
			`[ -e "$f" ] && mv "$f" "taken-$f" 2>/dev/null && cat "taken-$f" && hit=1; done; ` +
			`[ -n "$hit" ] && exit 0; [ -e ${q(done)} ] && echo DONE && exit 0; sleep 0.1; done; exit 0`);
		const lines = out.split("\n").filter((l) => l.startsWith("{"));
		for (const request of lines.map((l) => JSON.parse(l))) {
			let answer;
			try {
				answer = { value: await ops[request.op](request) };
			} catch (error) {
				answer = { error: String(error?.message ?? error) };
			}
			await tools.write({ path: `${dir}/res-${request.id}.json`, content: JSON.stringify(answer) });
		}
		if (lines.length === 0 && out.includes("DONE")) return await running;
	}
}

// Roam watches a worker's folder and every folder above it until the worker has no folder of its own: archiving or
// deleting the folder is not enough, and macOS refuses a server more than 4,096 watched paths. So a worker no run needs
// gives its folder up and is archived. Each one stalls the server for up to a second, so a round takes only a few.
async function retire(limit) {
	const retired = [];
	try {
		const idle = (await agents("list")({ archived: true })).agents
			.filter((a) => a.name.startsWith("pipeline-") && a.state !== "working");
		if (idle.length === 0) return { retired };
		const answer = await cli(["held-workers"]);
		if (answer.code !== 0) return { retired, retireError: answer.output };
		const held = JSON.parse(answer.output);
		const inside = (a, folder) => a.location?.folder.startsWith(folder + "/");
		// Planners work in the checkout, the others below its .pipeline. A checkout nested in it has runs of its own. An
		// archived worker listed in the checkout itself gave its folder up already: the list shows the main agent's.
		const ours = (a) => inside(a, held.repo + "/.pipeline") || (!a.archived && a.location?.folder === held.repo);
		const settled = idle.filter((a) => ours(a) && !held.names.includes(a.name) &&
			!held.folders.some((folder) => inside(a, folder)));
		for (const { name } of settled.slice(0, limit)) {
			await agents("update")({ name, location: null });
			await agents("stop")({ name, archive: true });
			retired.push(name);
		}
		return { retired };
	} catch (error) {
		return { retired, retireError: String(error?.message ?? error) }; // The run matters more.
	}
}

if (args.retire) {
	const all = [];
	for (;;) {
		const { retired, retireError } = await retire(5);
		all.push(...retired);
		if (retireError || retired.length < 5) return { retired: all, ...(retireError ? { retireError } : {}) };
		await sh("sleep 8"); // Lets the server breathe between the stalls.
	}
}
if (args.argv) return { ...(await cli(args.argv)), messages };

const working = async () => (await agents("list")({})).agents
	.filter((a) => a.name.startsWith("pipeline-") && a.state === "working").map((a) => a.name).sort().join();
const now = async () => Number(await sh("date +%s"));
const end = (await now()) + 60 * (args.minutes ?? 30);
for (;;) {
	const tick = await cli(["tick-all"]);
	const { retireError } = await retire(5);
	const status = await cli(["status", args.watch, "--brief"]);
	const state = status.code === 0 ? JSON.parse(status.output) : undefined;
	if (state === undefined || !["running", "summarizing", "clarifying"].includes(state.status) || (await now()) >= end)
		return { tick, status: state ?? status, messages, ...(retireError ? { retireError } : {}) };
	// Tick when a worker ends, else each minute (leases expire after two).
	const before = await working();
	if (state.status === "clarifying" && before === "") return { status: state, messages };
	for (let i = 0; i < 18 && before !== "" && (await working()) === before; i++) await sh("sleep 3");
	if (before === "") await sh("sleep 2");
}
