---
name: technical-seo-persian
description: Technical SEO checklist and JSON-LD structured data patterns for Persian (fa-IR) static showcase websites and article hubs.
---

# Technical SEO & Structured Data Skill (Persian `fa-IR`)

Adapted from `joshbuchea/HEAD`, Schema.org specifications, and Core Web Vitals best practices.

## 1. Document Head & Meta Essentials
- `<meta charset="utf-8">` and `<meta name="viewport" content="width=device-width, initial-scale=1">`.
- Unique, keyword-focused `<title>` (<= 60 chars) and compelling Persian `<meta name="description">` (130–160 chars) on every page and article.
- `<link rel="canonical" href="...">` + `<link rel="alternate" hreflang="fa-IR" href="...">`.
- Complete OpenGraph (`og:type`, `og:locale="fa_IR"`, `og:title`, `og:description`, `og:image`, `og:url`, `og:site_name`) and Twitter Card (`twitter:card="summary_large_image"`).

## 2. Schema.org JSON-LD (Zero Syntax Errors)
- **Home Page:** Embed `SoftwareApplication` (free `price: "0"`, `operatingSystem: "Telegram, Web"`, `inLanguage: "fa"`, `featureList`) + `FAQPage` (`mainEntity` Q&A array) + `WebSite`.
- **Article Pages:** Embed `Article` / `BlogPosting` (`headline`, `description`, `inLanguage: "fa-IR"`, `datePublished`, `dateModified`, `author`, `publisher`, `image`, `mainEntityOfPage`) + `BreadcrumbList`.

## 3. Crawlability, Semantics & Performance
- Semantic landmarks: `<header>`, `<nav>`, `<main>`, `<article>`, `<section>`, `<footer>`, single `<h1>` per page, logical `<h2>`/`<h3>` hierarchy.
- `sitemap.xml` listing every canonical URL with `<lastmod>`, `<changefreq>`, and `<priority>`.
- `robots.txt` allowing indexing and referencing `Sitemap:`.
- Zero broken internal links, explicit `width`/`height` + `alt` on every `<img>`, lazy-loading below the fold, and zero heavy third-party JS trackers.
