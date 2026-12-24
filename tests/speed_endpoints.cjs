// Which server web/speedtest.js picks, with fetch stubbed. Run by test_speed_endpoints.py.
const fs=require("fs"),src=fs.readFileSync(process.argv[2],"utf8");
async function t(name,up,colos,want){
 const hits=[];
 global.window={};Object.defineProperty(global,"navigator",{value:{},configurable:true});
 global.fetch=async u=>{const h=new URL(u).host;hits.push(h);if(!up[h])throw new Error("down");
  return {ok:true,text:async()=>"colo="+colos[h]+"\n",arrayBuffer:async()=>new ArrayBuffer(0),headers:{get:()=>""}}};
 (0,eval)(src.replace("window.SpeedTest = { run };","window.SpeedTest={pick:async s=>{await pickEndpoint(s);return [BASE,SID]}};"));
 let got;try{got=(await window.SpeedTest.pick("abc")).join("|")}catch(e){got=e.message}
 const ok=got.startsWith(want);console.log(ok?"PASS":"FAIL",name,"->",got);if(!ok)process.exitCode=1}
const I="speed-in.isitfast.cloud",J="speed-in2.isitfast.cloud",O="speed.isitfast.cloud",F="speed.cloudflare.com";
(async()=>{
await t("mumbai up",{[I]:1,[O]:1,[F]:1},{[O]:"BLR"},"https://"+I+"|abc");
await t("mumbai down, backup up",{[J]:1,[O]:1,[F]:1},{[O]:"BLR"},"https://"+J+"|abc");
await t("mumbai down, worker BLR",{[O]:1,[F]:1},{[O]:"BLR",[F]:"BLR"},"https://"+O+"|abc");
await t("mumbai down, worker SIN, public BLR",{[O]:1,[F]:1},{[O]:"SIN",[F]:"BLR"},"https://"+F+"|");
await t("mumbai down, all abroad",{[O]:1,[F]:1},{[O]:"MRS",[F]:"SIN"},"Couldn't reach");
await t("all down",{},{},"Couldn't reach");
})();