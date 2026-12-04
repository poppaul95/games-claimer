#!/usr/bin/env node

import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { execSync } from 'child_process';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const HOME_SERVER_DIR = path.resolve(__dirname, '..');
const DATA_DIR = path.resolve(__dirname, 'data');

// Load environment variables from home-server's .env file
function loadEnv() {
  const envPath = path.join(HOME_SERVER_DIR, '.env');
  if (!fs.existsSync(envPath)) {
    console.error('[-] .env file not found at:', envPath);
    return;
  }
  const content = fs.readFileSync(envPath, 'utf8');
  content.split('\n').forEach(line => {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#')) return;
    const index = trimmed.indexOf('=');
    if (index === -1) return;
    const key = trimmed.substring(0, index).trim();
    let val = trimmed.substring(index + 1).trim();
    // Strip surrounding quotes if present
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.substring(1, val.length - 1);
    }
    process.env[key] = val;
  });
}

loadEnv();

const DISCORD_WEBHOOK_URL = process.env.GAMES_DISCORD_WEBHOOK_URL || process.env.DISCORD_WEBHOOK_URL;
if (!DISCORD_WEBHOOK_URL) {
  console.error('[-] ERROR: Neither GAMES_DISCORD_WEBHOOK_URL nor DISCORD_WEBHOOK_URL defined in .env');
  process.exit(1);
}

// Helper to read and parse state from JSON databases
function readDbState() {
  const state = {
    epic: {},
    gog: {},
    prime: {},
    steam: {}
  };

  const files = {
    epic: path.join(DATA_DIR, 'epic-games.json'),
    gog: path.join(DATA_DIR, 'gog.json'),
    prime: path.join(DATA_DIR, 'prime-gaming.json'),
    steam: path.join(DATA_DIR, 'steam-games.json')
  };

  for (const [key, filePath] of Object.entries(files)) {
    if (fs.existsSync(filePath)) {
      try {
        const raw = fs.readFileSync(filePath, 'utf8');
        const db = JSON.parse(raw);
        // Lowdb saves under db.data. We extract all users and their games.
        if (db && db.data) {
          for (const user of Object.keys(db.data)) {
            const userGames = db.data[user];
            if (userGames) {
              for (const [gameId, game] of Object.entries(userGames)) {
                // Key state by store and gameId (stable across username/email migrations)
                state[key][gameId] = {
                  title: game.title || gameId,
                  status: game.status,
                  code: game.code,
                  store: game.store || (key === 'epic' ? 'Epic Games' : key === 'gog' ? 'GOG' : key === 'steam' ? 'Steam' : 'Prime Gaming'),
                  time: game.time
                };
              }
            }
          }
        }
      } catch (err) {
        console.error(`[-] Failed to parse ${key} database:`, err.message);
      }
    }
  }

  return state;
}

function addChunkedFields(embed, title, items, formatItem) {
  if (!items || items.length === 0) return;
  const chunks = [];
  let currentChunk = [];
  let currentLength = 0;

  for (const item of items) {
    const line = formatItem(item);
    // Keep under Discord's 1024 character limit per field value
    if (currentLength + line.length + 1 > 950 && currentChunk.length > 0) {
      chunks.push(currentChunk.join('\n'));
      currentChunk = [];
      currentLength = 0;
    }
    currentChunk.push(line);
    currentLength += line.length + 1;
  }
  if (currentChunk.length > 0) {
    chunks.push(currentChunk.join('\n'));
  }

  // Discord allows up to 25 fields per embed
  chunks.slice(0, 10).forEach((chunk, index) => {
    embed.fields.push({
      name: index === 0 ? title : `${title} (cont. ${index + 1})`,
      value: chunk,
      inline: false
    });
  });
}

async function sendDiscordNotification(claimed, failed, manual) {
  const embed = {
    title: '🎮 Free Games Claimer Update',
    color: 0x0F6E56, // Brand Teal accent
    description: 'Daily automated claim process has finished.',
    fields: [],
    timestamp: new Date().toISOString(),
    footer: {
      text: 'ppaul.ro Home Server'
    }
  };

  if (claimed.length === 0 && failed.length === 0 && manual.length === 0) {
    embed.fields.push({
      name: 'ℹ️ Daily Update',
      value: 'No new games were available or claimed today.',
      inline: false
    });
  }

  addChunkedFields(
    embed,
    '✅ Successfully Claimed',
    claimed,
    g => `**${g.title}** (${g.store})`
  );

  addChunkedFields(
    embed,
    '🔑 Codes Generated (Manual Claim Required)',
    manual,
    g => `**${g.title}** (${g.store}): \`${g.code}\`\nRedeem on your dashboard.`
  );

  addChunkedFields(
    embed,
    '❌ Failed Claims (Requires Interaction/VNC)',
    failed,
    g => `**${g.title}** (${g.store}) - *${g.status}*`
  );

  const payload = {
    embeds: [embed]
  };

  try {
    const response = await fetch(DISCORD_WEBHOOK_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!response.ok) {
      const errBody = await response.text().catch(() => '');
      console.error('[-] Failed to send Discord notification. HTTP status:', response.status, errBody);
    } else {
      console.log('[+] Discord notification sent successfully.');
    }
  } catch (err) {
    console.error('[-] Discord webhook request error:', err.message);
  }
}

async function run() {
  console.log('[+] Reading state before claiming...');
  const beforeState = readDbState();

  console.log('[+] Running free-games-claimer container via Docker Compose...');
  try {
    // Start container and wait for its completion (up --no-deps -d ensures it is created/recreated if missing)
    execSync('docker compose up --no-deps -d fgc && docker wait fgc', {
      cwd: HOME_SERVER_DIR,
      stdio: 'inherit'
    });
    console.log('[+] Container execution finished.');
  } catch (err) {
    console.error('[-] Error during container run:', err.message);
    // Continue parsing even if the container exits with an error (e.g. timeout on captcha)
  }

  console.log('[+] Reading state after claiming...');
  const afterState = readDbState();

  // Find differences
  const claimed = [];
  const failed = [];
  const manual = [];

  for (const category of ['epic', 'gog', 'prime', 'steam']) {
    const beforeCategory = beforeState[category];
    const afterCategory = afterState[category];

    for (const [key, afterGame] of Object.entries(afterCategory)) {
      const beforeGame = beforeCategory[key];

      // If it's a new claim, or the status changed to claimed/failed/code generated
      const statusChanged = !beforeGame || beforeGame.status !== afterGame.status || beforeGame.code !== afterGame.code;

      if (statusChanged) {
        // If there's a code, it's manual redemption
        if (afterGame.code) {
          manual.push(afterGame);
        } else if (afterGame.status === 'claimed' || afterGame.status === 'claimed and redeemed' || afterGame.status === 'claimed and redeemed?') {
          claimed.push(afterGame);
        } else if (afterGame.status && afterGame.status.toLowerCase().includes('failed')) {
          failed.push(afterGame);
        }
      }
    }
  }

  console.log(`[+] Found new updates: ${claimed.length} claimed, ${manual.length} manual codes, ${failed.length} failed.`);

  await sendDiscordNotification(claimed, failed, manual);
}

run().catch(err => {
  console.error('[-] Fatal error running claimer:', err);
});
