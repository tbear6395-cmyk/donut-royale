'use strict';
// Load before the local Bedrock bot with node -r ./bot-balance.cjs index.js.
const fs = require('node:fs');
const {randomUUID} = require('node:crypto');
const bedrock = require('bedrock-protocol');
const env = fs.existsSync('.env') ? fs.readFileSync('.env','utf8') : '';
const key = process.env.BOT_API_KEY || env.match(/^\s*BOT_API_KEY\s*=\s*["']?([^"'\s#]+)/m)?.[1];
if (!key) throw Error('Missing BOT_API_KEY in .env');
const endpoint = 'https://donut-royale.onrender.com/api/bot/balance';

function normalize(line) {
  return String(line).replace(/§[0-9a-fk-or]/gi,'').trim();
}

function monitor(client) {
  let timer, pending, lastPayment = 0;
  const queue = client.queue;
  client.queue = function(name, packet, ...args) {
    if (name === 'command_request' && /^\/pay\s/i.test(packet.command)) lastPayment = Date.now();
    return queue.call(this, name, packet, ...args);
  };
  function request() {
    if (Date.now() - lastPayment < 23000) return;
    const uuid = randomUUID();
    pending = {uuid, expires: Date.now()+10000};
    try {
      client.queue('command_request', {command:'/balance', origin:{type:'player',uuid,request_id:'',player_entity_id:0n},internal:false,version:'latest'});
    } catch (error) {
      pending = null;
      console.warn('Balance request failed:', error.message);
    }
  }
  async function report(line) {
    if (!pending || Date.now()>pending.expires) return;
    const match = normalize(line).match(/^You have\s+\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)$/i);
    if (!match) return;
    pending = null;
    const amount = match[1].replace(/,/g,'');
    try {
      const response = await fetch(endpoint,{method:'POST',headers:{'Content-Type':'application/json','X-Bot-Api-Key':key},
        body:JSON.stringify({amount}),signal:AbortSignal.timeout(8000)});
      if (!response.ok) throw Error('HTTP '+response.status);
      console.log('Bot balance synced:', match[1]);
    } catch (error) {
      console.warn('Balance sync failed:', error.message);
    }
  }
  client.on('text', packet=>{
    if (['system','raw'].includes(packet.type) && !packet.source_name) void report(packet.message);
  });
  client.on('command_output', packet=>{
    if (!pending || packet.origin?.uuid !== pending.uuid) return;
    for (const message of packet.output_messages || []) void report(message.message_id);
  });
  client.once('spawn',()=>{
    timer = setInterval(request,30000);
    request();
  });
  function stop() { clearInterval(timer); pending=null; }
  client.once('close',stop);
  client.once('disconnect',stop);
}
const createClient = bedrock.createClient;
bedrock.createClient = function(...args) {
  const client = createClient.apply(this,args);
  monitor(client);
  return client;
};
