import type { APIRoute } from 'astro';
import { ALL_CATEGORIES, getAllArticles, getAllTags, type ArticleCategory } from '../data/articles';
import { LANGS, localizePath } from '../data/i18n';

export const prerender = true;

const SITE_URL = 'https://honda.cat';
const PAGE_SIZE = 12;

function escapeXml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

interface SitemapEntry {
  basePath: string;
  lastmod?: string;
}

export const GET: APIRoute = () => {
  const articles = getAllArticles();
  const latestPublishedAt = articles[0]?.publishedAt;
  const totalPages = Math.ceil(articles.length / PAGE_SIZE);
  const categories: ArticleCategory[] = [...ALL_CATEGORIES, 'world'];
  const tags = getAllTags();

  const entries: SitemapEntry[] = [
    { basePath: '/', lastmod: latestPublishedAt },
    { basePath: '/articles/', lastmod: latestPublishedAt },
    { basePath: '/schedule/', lastmod: latestPublishedAt },
    { basePath: '/kyushu/', lastmod: latestPublishedAt },
    { basePath: '/cats/', lastmod: latestPublishedAt },
    { basePath: '/about/', lastmod: latestPublishedAt }
  ];

  for (let p = 2; p <= totalPages; p++) {
    entries.push({ basePath: `/articles/page/${p}/`, lastmod: latestPublishedAt });
  }

  for (const cat of categories) {
    entries.push({ basePath: `/articles/category/${cat}/`, lastmod: latestPublishedAt });
  }

  for (const article of articles) {
    entries.push({ basePath: `/articles/${article.slug}/`, lastmod: article.publishedAt });
  }

  for (const tag of tags) {
    entries.push({ basePath: `/articles/tag/${encodeURIComponent(tag)}/` });
  }

  const urlBlocks: string[] = [];

  for (const entry of entries) {
    const jaUrl = escapeXml(`${SITE_URL}${localizePath(entry.basePath, 'ja')}`);
    const caUrl = escapeXml(`${SITE_URL}${localizePath(entry.basePath, 'ca')}`);
    const enUrl = escapeXml(`${SITE_URL}${localizePath(entry.basePath, 'en')}`);

    const alternates = [
      `    <xhtml:link rel="alternate" hreflang="ja" href="${jaUrl}" />`,
      `    <xhtml:link rel="alternate" hreflang="ca" href="${caUrl}" />`,
      `    <xhtml:link rel="alternate" hreflang="en" href="${enUrl}" />`,
      `    <xhtml:link rel="alternate" hreflang="x-default" href="${jaUrl}" />`
    ].join('\n');

    const lastmodTag = entry.lastmod ? `\n    <lastmod>${escapeXml(entry.lastmod)}</lastmod>` : '';

    for (const lang of LANGS) {
      const loc = escapeXml(`${SITE_URL}${localizePath(entry.basePath, lang)}`);
      urlBlocks.push(
        `  <url>\n    <loc>${loc}</loc>${lastmodTag}\n${alternates}\n  </url>`
      );
    }
  }

  const xml = `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"\n        xmlns:xhtml="http://www.w3.org/1999/xhtml">\n${urlBlocks.join('\n')}\n</urlset>\n`;

  return new Response(xml, {
    headers: {
      'Content-Type': 'application/xml; charset=utf-8'
    }
  });
};
