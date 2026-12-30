import type { Lang } from './i18n';

export interface CatDialogue {
  speaker: 'marc' | 'suzuka' | 'naomi';
  mood?: string;
  text: string;
}

export interface ArticleSection {
  heading: string;
  body: string;
}

export interface ResultRow {
  pos: string;
  riderOrTeam: string;
  machine: string;
  timeOrNote: string;
}

export interface SnsCiteItem {
  platform: 'X' | 'YouTube' | 'OfficialWeb' | 'Facebook' | 'Instagram';
  citationType?: 'direct_post' | 'hashtag_hub' | 'official_channel' | 'official_web';
  accountName: string;
  handle: string;
  url: string;
  postUrl?: string;
  publishedDate?: string;
  mediaUrls?: string[];
  verifiedAt?: string;
  quotedPostText: Record<Lang, string>;
  editorialCommentary: Record<Lang, string>;
}

export interface FactSource {
  title: string;
  url: string;
}

export interface FactCheckMeta {
  verified: boolean;
  verifiedAt: string;
  basis: Record<Lang, string>;
  sources: FactSource[];
}

export interface DiagramPanel {
  statusType: 'good' | 'bad' | 'detail';
  statusLabel: string;
  title: string;
  caption: string;
  keyMetric?: string;
  badge?: string;
}

export interface LocalizedDiagram {
  tag?: string;
  title: string;
  caption: string;
  panels: DiagramPanel[];
}

export interface LocalizedArticleContent {
  title: string;
  subtitle: string;
  summary: string;
  highlightPoint: string;
  sections: ArticleSection[];
  resultTableTitle?: string;
  results?: ResultRow[];
  catDialogues: CatDialogue[];
  diagram?: LocalizedDiagram;
}

export interface BreakingNewsMeta {
  canonicalEventKey: string;
  eventType: string;
  impactScore: number;
  sensitivityLevel?: 'normal' | 'tribute_respectful' | 'sensitive_hold';
  detectedAt?: string;
}

export interface ArticleData {
  id: string;
  slug: string;
  publishedAt: string;
  publishAt?: string;
  category: 'motogp' | 'sbk' | 'world' | 'kyushu' | 'endurance-fun' | 'all-japan' | 'spotlight' | 'maintenance';
  articleType: 'preview' | 'digest' | 'spotlight' | 'maintenance' | 'breaking';
  circuit: string;
  region: string;
  featuredCat: 'marc' | 'suzuka' | 'naomi';
  heroImage: string;
  tags: string[];
  breakingMeta?: BreakingNewsMeta;
  snsCitations?: SnsCiteItem[];
  factCheck?: FactCheckMeta;
  eventMeta: {
    date: string;
    venue: Record<Lang, string>;
    weather: Record<Lang, string>;
  };
  locales: Record<Lang, LocalizedArticleContent>;
}

const articleModules = import.meta.glob('./articles/*.json', { eager: true });

export type ArticleCategory = 'motogp' | 'sbk' | 'world' | 'kyushu' | 'endurance-fun' | 'all-japan' | 'spotlight' | 'maintenance';

export const ALL_CATEGORIES: ArticleCategory[] = [
  'motogp',
  'sbk',
  'kyushu',
  'endurance-fun',
  'all-japan',
  'spotlight',
  'maintenance'
];

function isArticlePublished(article: ArticleData): boolean {
  if (!article.publishAt) return true;
  if (typeof process !== 'undefined' && process.env?.INCLUDE_SCHEDULED_ARTICLES === 'true') {
    return true;
  }
  const publishMs = Date.parse(article.publishAt);
  if (Number.isNaN(publishMs)) return true;
  const rawLead = typeof process !== 'undefined' ? Number(process.env?.PUBLISH_LEAD_MINUTES || '0') : 0;
  const leadMinutes = Number.isFinite(rawLead) && rawLead > 0 ? rawLead : 0;
  return publishMs <= Date.now() + leadMinutes * 60_000;
}

export function getAllArticles(): ArticleData[] {
  const articles = Object.values(articleModules)
    .map((mod: any) => mod.default || mod)
    .filter((article: ArticleData) => isArticlePublished(article)) as ArticleData[];
  return articles.sort((a, b) => b.publishedAt.localeCompare(a.publishedAt));
}

export function getArticlesByCategory(category: string): ArticleData[] {
  if (category === 'world') {
    return getAllArticles().filter((a) => a.category === 'motogp' || a.category === 'sbk' || (a.category as string) === 'world');
  }
  return getAllArticles().filter((a) => a.category === category);
}

export function getAllTags(): string[] {
  const articles = getAllArticles();
  const tagSet = new Set<string>();
  articles.forEach((a) => {
    (a.tags || []).forEach((t) => {
      const trimmed = t.trim();
      if (trimmed) tagSet.add(trimmed);
    });
  });
  return Array.from(tagSet).sort((a, b) => a.localeCompare(b, 'ja'));
}

export function getArticlesByTag(tag: string): ArticleData[] {
  const target = tag.trim().toLowerCase();
  return getAllArticles().filter((a) =>
    (a.tags || []).some((t) => t.trim().toLowerCase() === target)
  );
}
