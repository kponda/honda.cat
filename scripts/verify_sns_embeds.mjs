#!/usr/bin/env node
/**
 * scripts/verify_sns_embeds.mjs
 * Zero-dependency build-time regression guardrail for honda.cat X/SNS embeds.
 *
 * Checks:
 *  1. Every article JSON in src/data/articles/*.json has >= 1 verified
 *     photo-attached X post (`platform: "X"`, `citationType: "direct_post"`,
 *     specific `/status/<id>` postUrl, >= 1 `https://pbs.twimg.com/` mediaUrl).
 *  2. Every `platform: "X"` citation in every article is a photo-attached
 *     `direct_post` (no profile-only or photo-less X cards allowed).
 *  3. `src/components/SnsEmbedSection.astro` keeps the widgets.js loader,
 *     does NOT hardcode `data-theme="dark"` on `blockquote.twitter-tweet`,
 *     and does NOT duplicate the `𝕏` icon in `viewActionLabels.X`.
 *  4. Optional `--check-live`: verifies every X citation against X's official
 *     oEmbed endpoint and HEAD-checks every `mediaUrls` photo URL.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT = path.resolve(__dirname, '..');
const ARTICLES_DIR = path.join(ROOT, 'src', 'data', 'articles');
const SNS_COMPONENT = path.join(ROOT, 'src', 'components', 'SnsEmbedSection.astro');

const X_STATUS_RE = /^https?:\/\/(?:www\.)?(?:x\.com|twitter\.com)\/([^/]+)\/status\/(\d+)/i;
const CHECK_LIVE = process.argv.includes('--check-live');

const errors = [];
const liveTargets = [];

// 1. Validate article JSON files
const articleFiles = fs
  .readdirSync(ARTICLES_DIR)
  .filter((name) => name.endsWith('.json'))
  .sort();

for (const name of articleFiles) {
  const fullPath = path.join(ARTICLES_DIR, name);
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(fullPath, 'utf8'));
  } catch (err) {
    errors.push(`[${name}] Invalid JSON: ${err.message}`);
    continue;
  }

  const citations = Array.isArray(doc.snsCitations) ? doc.snsCitations : [];
  if (citations.length === 0) {
    errors.push(`[${name}] Missing or empty snsCitations`);
    continue;
  }

  let hasValidPhotoX = false;
  citations.forEach((cite, idx) => {
    if (!cite || typeof cite !== 'object') {
      errors.push(`[${name}] snsCitations[${idx}] is not an object`);
      return;
    }

    if (cite.platform === 'X') {
      const postUrl = String(cite.postUrl || '');
      const statusMatch = postUrl.match(X_STATUS_RE);
      const mediaUrls = Array.isArray(cite.mediaUrls) ? cite.mediaUrls : [];
      const validMedia = mediaUrls.filter(
        (u) => typeof u === 'string' && u.startsWith('https://pbs.twimg.com/')
      );

      if (cite.citationType !== 'direct_post') {
        errors.push(
          `[${name}] snsCitations[${idx}] (X) must have citationType="direct_post", got "${cite.citationType}"`
        );
      }
      if (!statusMatch) {
        errors.push(
          `[${name}] snsCitations[${idx}] (X) must have a specific /status/<id> postUrl, got "${postUrl || cite.url || ''}"`
        );
      }
      if (validMedia.length === 0) {
        errors.push(
          `[${name}] snsCitations[${idx}] (X) must have >= 1 https://pbs.twimg.com/ URL in mediaUrls`
        );
      }
      if (validMedia.length !== mediaUrls.length) {
        errors.push(
          `[${name}] snsCitations[${idx}] (X) contains invalid URL(s) in mediaUrls`
        );
      }

      if (cite.citationType === 'direct_post' && statusMatch && validMedia.length > 0) {
        hasValidPhotoX = true;
        if (CHECK_LIVE) {
          liveTargets.push({
            file: name,
            idx,
            handle: statusMatch[1],
            id: statusMatch[2],
            postUrl,
            mediaUrls: validMedia
          });
        }
      }
    }
  });

  if (!hasValidPhotoX) {
    errors.push(
      `[${name}] Must contain at least 1 verified photo-attached X post (platform="X", citationType="direct_post", /status/<id>, pbs.twimg.com mediaUrl)`
    );
  }
}

// 2. Guard SnsEmbedSection.astro against UI/loader regressions
if (!fs.existsSync(SNS_COMPONENT)) {
  errors.push('Missing src/components/SnsEmbedSection.astro');
} else {
  const src = fs.readFileSync(SNS_COMPONENT, 'utf8');
  if (!src.includes('https://platform.twitter.com/widgets.js')) {
    errors.push('[SnsEmbedSection.astro] Missing https://platform.twitter.com/widgets.js loader');
  }
  if (/<blockquote[^>]*class="twitter-tweet"[^>]*data-theme="dark"/i.test(src)) {
    errors.push('[SnsEmbedSection.astro] Must not hardcode data-theme="dark" on blockquote.twitter-tweet');
  }
  const xLabelBlock = src.match(/X:\s*\{[\s\S]*?\}/);
  if (xLabelBlock && xLabelBlock[0].includes('𝕏')) {
    errors.push('[SnsEmbedSection.astro] viewActionLabels.X must not include duplicate "𝕏" icon');
  }
}

// 3. Optional live network check (--check-live)
async function checkWithConcurrency(items, worker, limit = 10) {
  let cursor = 0;
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (cursor < items.length) {
      const i = cursor++;
      await worker(items[i]);
    }
  });
  await Promise.all(runners);
}

if (CHECK_LIVE && liveTargets.length > 0) {
  console.log(`🌐 Live-checking ${liveTargets.length} X citation(s) (oEmbed + mediaUrls HEAD)...`);
  await checkWithConcurrency(liveTargets, async (target) => {
    const oembedUrl = `https://publish.twitter.com/oembed?url=${encodeURIComponent(
      `https://twitter.com/${target.handle}/status/${target.id}`
    )}&omit_script=true`;
    try {
      const resp = await fetch(oembedUrl, {
        headers: { 'User-Agent': 'Mozilla/5.0' },
        signal: AbortSignal.timeout(10000)
      });
      if (!resp.ok) {
        errors.push(`[${target.file}] snsCitations[${target.idx}] oEmbed HTTP ${resp.status}: ${target.postUrl}`);
      }
    } catch (err) {
      errors.push(`[${target.file}] snsCitations[${target.idx}] oEmbed error: ${err.message} (${target.postUrl})`);
    }

    for (const mUrl of target.mediaUrls) {
      try {
        const resp = await fetch(mUrl, {
          method: 'HEAD',
          headers: { 'User-Agent': 'Mozilla/5.0' },
          signal: AbortSignal.timeout(10000)
        });
        if (!resp.ok) {
          errors.push(`[${target.file}] snsCitations[${target.idx}] media HTTP ${resp.status}: ${mUrl}`);
        }
      } catch (err) {
        errors.push(`[${target.file}] snsCitations[${target.idx}] media error: ${err.message} (${mUrl})`);
      }
    }
  });
}

if (errors.length > 0) {
  console.error(`❌ SNS Embed Verification FAILED (${errors.length} error(s)):`);
  for (const err of errors) {
    console.error(`  - ${err}`);
  }
  process.exit(1);
}

console.log(
  `✅ SNS Embed Verification passed for ${articleFiles.length} article(s)` +
    (CHECK_LIVE ? ` (live-checked ${liveTargets.length} X citation(s)).` : '.')
);
