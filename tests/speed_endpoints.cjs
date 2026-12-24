// Which server web/speedtest.js uses, with the network stubbed. Run by test_speed_endpoints.py.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const I = "speed-in.isitfast.cloud", J = "speed-in2.isitfast.cloud", O = "speed.isitfast.cloud", F = "speed.cloudflare.com";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });

function check(name, got, want) {
  const ok = got.startsWith(want);
  console.log(ok ? "PASS" : "FAIL", name, "->", got);
  if (!ok) process.exitCode = 1;
}

// servers: host -> { probe, down, up } HTTP statuses (default 200); a host that is missing is unreachable.
// after: down/up only start failing this many ms after the first transfer of that kind
function stub(servers, colos) {
  globalThis.window = {};
  const first = {};
  const failing = (s, kind) => s[kind] && Date.now() - (first[kind] ??= Date.now()) >= (s.after || 0);
  globalThis.fetch = async (u) => {
    const url = new URL(u), s = servers[url.host];
    if (!s) throw new Error("down");
    if (url.pathname === "/cdn-cgi/trace") return new Response(`colo=${colos[url.host]}\n`);
    if (url.searchParams.get("bytes") === "0") return new Response("", { status: (url.searchParams.has("probe") && s.probe) || 200 });
    await sleep(5);
    return failing(s, "down") ? new Response("busy", { status: s.down }) : new Response(new Uint8Array(20000));
  };
  globalThis.XMLHttpRequest = class {
    constructor() { this.upload = {}; this.status = 0; this.responseText = ""; }
    open(_, u) { this.host = new URL(u).host; }
    abort() { this.gone = true; this.onloadend(); }
    async send(body) {
      await sleep(5);
      if (this.gone) return;
      this.upload.onprogress({ loaded: body.size });
      this.upload.onload();
      this.status = failing(servers[this.host], "up") ? servers[this.host].up : 200;
      this.onloadend();
    }
  };
}

async function pick(name, servers, colos, want) {
  stub(servers, colos);
  (0, eval)(src.replace("window.SpeedTest = { run };", "window.SpeedTest = { pick: async (s) => { await pickEndpoint(s); return [BASE, SID]; } };"));
  check(name, await window.SpeedTest.pick("abc").then((r) => r.join("|"), (e) => e.message), want);
}

async function run(name, servers, colos, want) {
  stub(servers, colos);
  (0, eval)(src.replace(/minMs: \d+/g, "minMs: 100").replace(/maxMs: \d+/g, "maxMs: 400")
    .replace("TICK_MS = 250, WARMUP_MS = 1500", "TICK_MS = 10, WARMUP_MS = 30")
    .replace("window.SpeedTest = { run };", "window.SpeedTest = { run: async (o) => { const r = await run(o); return `${BASE} down=${r.down_mbps > 1} up=${r.up_mbps > 1}`; } };"));
  check(name, await window.SpeedTest.run({ network: "cellular", sid: "abc" }).catch((e) => e.message), want);
}

(async () => {
  const ok = {}, unreachable = "Couldn't reach", busy = "Our test servers are busy";
  await pick("mumbai up", { [I]: ok, [O]: ok, [F]: ok }, { [O]: "BLR" }, `https://${I}|abc`);
  await pick("mumbai down, backup up", { [J]: ok, [O]: ok, [F]: ok }, { [O]: "BLR" }, `https://${J}|abc`);
  await pick("backup busy, worker BLR", { [J]: { probe: 503 }, [O]: ok, [F]: ok }, { [O]: "BLR" }, `https://${O}|abc`);
  await pick("backup busy, all abroad", { [J]: { probe: 503 }, [O]: ok, [F]: ok }, { [O]: "SIN", [F]: "MRS" }, unreachable);
  await pick("mumbai down, worker BLR", { [O]: ok, [F]: ok }, { [O]: "BLR", [F]: "BLR" }, `https://${O}|abc`);
  await pick("mumbai down, worker SIN, public BLR", { [O]: ok, [F]: ok }, { [O]: "SIN", [F]: "BLR" }, `https://${F}|`);
  await pick("mumbai down, all abroad", { [O]: ok, [F]: ok }, { [O]: "MRS", [F]: "SIN" }, unreachable);
  await pick("all down", {}, {}, unreachable);
  await run("whole test on mumbai", { [I]: ok }, {}, `https://${I} down=true up=true`);
  await run("download refused, restarts on worker", { [J]: { down: 503 }, [O]: ok }, { [O]: "BLR" }, `https://${O} down=true up=true`);
  await run("upload refused, restarts on worker", { [J]: { up: 503 }, [O]: ok }, { [O]: "BLR" }, `https://${O} down=true up=true`);
  await run("download refused partway, restarts on worker", { [J]: { down: 503, after: 80 }, [O]: ok }, { [O]: "BLR" }, `https://${O} down=true up=true`);
  await run("upload refused partway, restarts on worker", { [J]: { up: 503, after: 80 }, [O]: ok }, { [O]: "BLR" }, `https://${O} down=true up=true`);
  await run("refused, nothing else in india", { [J]: { down: 503 }, [O]: ok }, { [O]: "SIN" }, busy);
})();
