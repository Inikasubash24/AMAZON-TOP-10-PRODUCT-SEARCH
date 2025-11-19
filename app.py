import os
from typing import Any, Dict, List, Optional

from flask import Flask, render_template, request, redirect, url_for, flash
import requests
from dotenv import load_dotenv
import sqlite3
from pathlib import Path
from os import getenv
try:
	from openai import OpenAI
except Exception:  # noqa: BLE001
	OpenAI = None  # type: ignore
try:
	from huggingface_hub import InferenceClient  # type: ignore
except Exception:  # noqa: BLE001
	InferenceClient = None  # type: ignore
try:
	from transformers import pipeline  # type: ignore
except Exception:  # noqa: BLE001
	pipeline = None  # type: ignore


load_dotenv()
# Set default if not provided via environment/.env (can be overridden by env)
os.environ.setdefault(
	"SERPAPI_API_KEY",
	"acd5beff4a8d952e6ea63c1dd1abb49bbfce090bf3449aa1f17096c770ebc9f5",
)


BASE_DIR = Path(__file__).resolve().parent


def create_app() -> Flask:
	app = Flask(__name__)
	app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-key")
	_init_db(_db_path())
	print(f"[DB] Using SQLite at: {_db_path()}")

	@app.route("/", methods=["GET"])
	def index():
		query = request.args.get("q", "").strip()
		if not query:
			return render_template("index.html", products=None, query="")

		api_key = os.getenv("SERPAPI_API_KEY")
		if not api_key:
			flash("Missing SERPAPI_API_KEY. Please set it in .env", "error")
			return render_template("index.html", products=None, query=query)

		try:
			products = search_amazon_top_products(query=query, api_key=api_key, limit=20)
			# Optionally generate improved names via LLM
			products = maybe_improve_titles(products)
			_save_products(query=query, products=products)
			return render_template("index.html", products=products, query=query)
		except Exception as exc:  # noqa: BLE001
			flash(f"Search failed: {exc}", "error")
			return render_template("index.html", products=None, query=query)

	@app.route("/debug/db", methods=["GET"])
	def debug_db():
		dbp = _db_path()
		try:
			with sqlite3.connect(dbp) as conn:
				cur = conn.cursor()
				cur.execute(
					"SELECT name FROM sqlite_master WHERE type='table' AND name='products'"
				)
				table_exists = cur.fetchone() is not None
				count = (
					conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
					if table_exists
					else 0
				)
			return {
				"db_path": dbp,
				"products_table_exists": table_exists,
				"row_count": count,
			}
		except Exception as exc:  # noqa: BLE001
			return {"db_path": dbp, "error": str(exc)}, 500

	@app.route("/history", methods=["GET"])
	def history():
		limit = min(int(request.args.get("limit", 50)), 200)
		with sqlite3.connect(_db_path()) as conn:
			conn.row_factory = sqlite3.Row
		rows = conn.execute(
				"""
				SELECT id, query, title, improved_title, price, rating, link, image, created_at
				FROM products
				ORDER BY id DESC
				LIMIT 10
				""",
				(limit,),
			).fetchall()
		return render_template("history.html", rows=rows, limit=limit)

	@app.route("/api/improve_title", methods=["POST"])
	def api_improve_title():
		try:
			data = request.get_json(silent=True) or {}
			title = str(data.get("title") or "").strip()
			brand = str(data.get("brand") or "").strip()
			specs = data.get("specs") or []
			link = str(data.get("link") or "").strip()
			if not title:
				return {"error": "Missing title"}, 400
			improved = improve_title_once(title=title, brand=brand, specs=specs)
			# If model echoed the input, force a deterministic rewrite so UI changes
			if not improved or improved.strip().lower() == title.strip().lower():
				improved = _force_rewrite(title=title, brand=brand, specs=specs)
			# Persist improved title if we can identify the row by link
			if link and improved and improved != title:
				_update_improved_title_by_link(link, improved)
			return {"improved_title": improved or title}
		except Exception as exc:  # noqa: BLE001
			return {"error": str(exc)}, 500

	@app.route("/dashboard", methods=["GET"])
	def dashboard():
		"""
		Show simple visual comparisons (rating distribution and price vs rating)
		for the latest search query.
		"""
		with sqlite3.connect(_db_path()) as conn:
			conn.row_factory = sqlite3.Row
			# Find the most recent query
			last_query_row = conn.execute(
				"SELECT query FROM products ORDER BY id DESC LIMIT 1"
			).fetchone()
			if not last_query_row:
				return render_template("dashboard.html", query=None, items=[])
			q = last_query_row["query"]
			rows = conn.execute(
				"""
				SELECT title, improved_title, price, rating, link, image
				FROM products
				WHERE query = ?
				ORDER BY id DESC
				LIMIT 10
				""",
				(q,),
			).fetchall()
		# Normalize price to float when possible for charts
		def parse_price(p: Optional[str]) -> Optional[float]:
			if not p:
				return None
			import re
			m = re.search(r"([0-9]+(?:[.,][0-9]+)?)", p.replace(",", ""))
			if not m:
				return None
			try:
				return float(m.group(1))
			except Exception:
				return None
		items = []
		for r in rows:
			items.append(
				{
					"title": r["improved_title"] or r["title"],
					"price": parse_price(r["price"]),
					"rating": float(r["rating"]) if r["rating"] is not None else None,
					"link": r["link"],
					"image": r["image"],
				}
			)
		return render_template("dashboard.html", query=q, items=items)

	return app


def search_amazon_top_products(query: str, api_key: str, limit: int = 10) -> List[Dict[str, Any]]:
	"""
	Fetch top Amazon products for a query using SerpAPI's Amazon engine.
	Returns a list of product dicts with normalized fields.
	"""
	products: List[Dict[str, Any]] = []
	page = 1
	# Fetch multiple pages until we have the desired number of products (cap at 5 pages)
	while len(products) < limit and page <= 5:
		params = {
			"engine": "amazon",
			"api_key": api_key,
			"amazon_domain": os.getenv("AMAZON_DOMAIN", "amazon.com"),
			"gl": os.getenv("AMAZON_GL", "us"),
			"hl": os.getenv("AMAZON_HL", "en"),
			# Amazon engine expects "k" (keyword), not "q"
			"k": query,
			"page": page,
		}
		resp = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
		if resp.status_code != 200:
			raise RuntimeError(f"SerpAPI error: HTTP {resp.status_code} - {resp.text[:200]}")
		data = resp.json()
		raw_results = data.get("organic_results") or []
		for item in raw_results:
			products.append(
				{
					"title": item.get("title"),
					"link": item.get("link"),
					"image": _extract_image_url(item),
					"price_raw": _extract_price_raw(item),
					"rating": _extract_rating(item),
					"ratings_total": item.get("ratings_total"),
					"brand": _extract_brand(item),
					"badge": item.get("badge"),
					"is_prime": bool(item.get("is_prime")),
					"specs": _extract_specs(item),
				}
			)
			if len(products) >= limit:
				break
		# Stop if this page had no results
		if not raw_results:
			break
		page += 1
	return products[:limit]


def _extract_image_url(item: Dict[str, Any]) -> Optional[str]:
	"""
	SerpAPI Amazon results may surface image URLs under different keys.
	Try common fields in order of likelihood.
	"""
	# Most common in Amazon engine
	for key in ("image", "thumbnail"):
		url = item.get(key)
		if isinstance(url, str) and url.startswith(("http://", "https://")):
			return url

	# Sometimes images are in a list
	images = item.get("images")
	if isinstance(images, list) and images:
		first = images[0]
		if isinstance(first, dict):
			link = first.get("link") or first.get("thumbnail")
			if isinstance(link, str) and link.startswith(("http://", "https://")):
				return link
		elif isinstance(first, str) and first.startswith(("http://", "https://")):
			return first

	return None


def _extract_price_raw(item: Dict[str, Any]) -> Optional[str]:
	# Common cases
	price = item.get("price")
	if isinstance(price, dict):
		if price.get("raw"):
			return price["raw"]
		# Sometimes price dict has min/max or extracted string fields
		for alt in ("extracted", "displayed_price", "min", "max", "from", "to"):
			val = price.get(alt)
			if isinstance(val, dict) and val.get("raw"):
				return val["raw"]
			if isinstance(val, str) and val.strip():
				return val.strip()
		value = price.get("value")
		currency = price.get("currency")
		if value is not None and currency:
			return f"{currency} {value}"
	if isinstance(price, str) and price.strip():
		return price.strip()

	# Alternative fields SerpAPI may return
	primary_price = item.get("primary_price")
	if isinstance(primary_price, dict) and primary_price.get("raw"):
		return primary_price["raw"]
	for alt_key in ("sale_price", "original_price", "price_str", "price_raw"):
		alt_val = item.get(alt_key)
		if isinstance(alt_val, dict) and alt_val.get("raw"):
			return alt_val["raw"]
		if isinstance(alt_val, str) and alt_val.strip():
			return alt_val.strip()

	# Prices array
	prices = item.get("prices")
	if isinstance(prices, list):
		for p in prices:
			if isinstance(p, dict):
				if p.get("raw"):
					return p["raw"]
				value = p.get("value")
				currency = p.get("currency")
				if value is not None and currency:
					return f"{currency} {value}"
	return None


def _extract_rating(item: Dict[str, Any]) -> Optional[float]:
	"""
	Normalize rating to a float when possible.
	Tries several common fields and parses strings like '4.5 out of 5'.
	"""
	r = item.get("rating")
	if isinstance(r, (int, float)):
		return float(r)
	if isinstance(r, str):
		val = _parse_rating_str(r)
		if val is not None:
			return val

	# Try alternative fields that sometimes contain rating as string
	for key in ("rating_string", "stars"):
		val = item.get(key)
		if isinstance(val, (int, float)):
			return float(val)
		if isinstance(val, str):
			parsed = _parse_rating_str(val)
			if parsed is not None:
				return parsed

	reviews = item.get("reviews")
	if isinstance(reviews, dict):
		val = reviews.get("rating") or reviews.get("stars")
		if isinstance(val, (int, float)):
			return float(val)
		if isinstance(val, str):
			parsed = _parse_rating_str(val)
			if parsed is not None:
				return parsed
		return None


def _parse_rating_str(text: str) -> Optional[float]:
	try:
		# Examples: "4.5", "4.5 out of 5", "4,3 sur 5", "4.5/5"
		import re

		m = re.search(r"(\d+[.,]?\d*)", text)
		if not m:
			return None
		num = m.group(1).replace(",", ".")
		return float(num)
	except Exception:  # noqa: BLE001
		return None


def _extract_brand(item: Dict[str, Any]) -> Optional[str]:
	for key in ("brand", "product_brand", "manufacturer", "by"):
		val = item.get(key)
		if isinstance(val, str) and val.strip():
			return val.replace("Brand:", "").strip()
	return None


def _extract_specs(item: Dict[str, Any]) -> Optional[List[str]]:
	"""
	Attempt to extract short product specification bullets.
	We try common SerpAPI fields and normalize to a short list.
	"""
	features = item.get("features")
	if isinstance(features, list):
		# Keep concise top bullets
		return [str(f).strip() for f in features if f][:4]

	about = item.get("about_this_item")
	if isinstance(about, list):
		return [str(f).strip() for f in about if f][:4]

	# Fallback to snippet/description split into short phrases
	for key in ("snippet", "description"):
		text = item.get(key)
		if isinstance(text, str) and text.strip():
			parts: List[str] = []
			# Split by common separators
			for chunk in text.replace("·", ".").split("."):
				chunk = chunk.strip(" \n\t-•")
				if len(chunk) >= 4:
					parts.append(chunk)
				if len(parts) >= 4:
					break
			return parts or [text.strip()]
	return None


# ---------- Persistence (SQLite) ----------

def _db_path() -> str:
	data_dir_env = os.getenv("DATA_DIR")
	data_dir = Path(data_dir_env) if data_dir_env else BASE_DIR
	data_dir.mkdir(parents=True, exist_ok=True)
	return str(data_dir / "products.db")


def _init_db(db_path: str) -> None:
	with sqlite3.connect(db_path) as conn:
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS products (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				query TEXT NOT NULL,
				title TEXT,
				improved_title TEXT,
				price TEXT,
				rating REAL,
				link TEXT,
				image TEXT,
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
			);
			"""
		)
		# Backward-compat: ensure columns exist for older DBs
		_ensure_column(conn, "products", "improved_title", "TEXT")
		conn.commit()


def _save_products(query: str, products: List[Dict[str, Any]]) -> None:
	if not products:
		return
	with sqlite3.connect(_db_path()) as conn:
		conn.executemany(
			"""
			INSERT INTO products (query, title, improved_title, price, rating, link, image)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			""",
			[
				(
					query,
					p.get("title"),
					p.get("improved_title"),
					p.get("price_raw"),
					_float_or_none(p.get("rating")),
					p.get("link"),
					p.get("image"),
				)
				for p in products
			],
		)
		conn.commit()


def _float_or_none(value: Any) -> Optional[float]:
	try:
		return float(value) if value is not None else None
	except Exception:  # noqa: BLE001
		return None


# ---------- LLM title improvement ----------

def maybe_improve_titles(products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
	api_key = getenv("OPENAI_API_KEY")
	if not api_key or OpenAI is None:
		return products
	try:
		client = OpenAI(api_key=api_key)
		model = getenv("OPENAI_MODEL", "gpt-4o-mini")
		# Prepare up to 10 rows with light context for better accuracy
		payload = [
			{
				"title": p.get("title") or "",
				"brand": p.get("brand") or "",
				"specs": p.get("specs") or [],
			}
			for p in products
		]
		prompt = _build_title_prompt(payload)
		resp = client.chat.completions.create(
			model=model,
			messages=[
				{
					"role": "system",
					"content": (
						"Rewrite e-commerce product titles to be concise and SEO-friendly. "
						"Rules: (1) Keep facts truthful from input; do not invent specs. "
						"(2) Preserve brand if present. (3) Emphasize high-intent keywords "
						"like 'pure', 'genuine', '925 sterling silver', 'AAA+', 'hypoallergenic', "
						"'women', 'men', 'gift', 'classic', 'minimalist' when supported by input. "
						"(4) Target ~60-70 chars; readable, title case. "
						"(5) DO NOT return the original title verbatim; meaningfully improve it—shorten, reorder, and add appropriate supported keywords. "
						"Return ONLY a JSON array of improved titles in the same order."
					),
				},
				{"role": "user", "content": prompt},
			],
			temperature=0.5,
		)
		text = resp.choices[0].message.content or "[]"
		import json
		improved: List[str] = []
		try:
			improved = json.loads(text)
		except Exception:
			# Fallback: try to extract JSON block
			import re
			m = re.search(r"\[.*\]", text, re.S)
			if m:
				improved = json.loads(m.group(0))
		if isinstance(improved, list):
			for idx, name in enumerate(improved[: len(products)]):
				if isinstance(name, str) and name.strip():
					products[idx]["improved_title"] = name.strip()
		return products
	except Exception:
		# Fail open if model not available or errors occur
		return products


def _build_title_prompt(items: List[Dict[str, Any]]) -> str:
	import json
	return (
		"Improve these product titles using the provided brand/specs when helpful.\n"
		"Respond with a JSON array of improved titles only.\n\n"
		f"{json.dumps(items, ensure_ascii=False, indent=2)}"
	)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, coltype: str) -> None:
	cur = conn.execute(f"PRAGMA table_info({table})")
	existing = [row[1] for row in cur.fetchall()]
	if column not in existing:
		conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def improve_title_once(title: str, brand: Optional[str], specs: Optional[List[str]]) -> str:
	"""
	Try NER-based rewrite with local transformers if enabled/available,
	then Hugging Face Inference API (if HF token/model configured),
	then fall back to OpenAI if available; otherwise return the original title.
	"""
	# 1) NER-based improver (local, deterministic) if requested
	use_ner = getenv("USE_NER", "0") in ("1", "true", "True")
	if use_ner and pipeline is not None:
		try:
			return _improve_with_ner(title=title, brand=brand, specs=specs)
		except Exception:
			pass

	# Prefer Hugging Face if configured
	hf_token = getenv("HF_TOKEN")
	hf_model = getenv("HF_MODEL", "google/flan-t5-large")
	if hf_token and InferenceClient is not None:
		try:
			client = InferenceClient(model=hf_model, token=hf_token)
			# Tunable decoding params for varied outputs
			def _getf(name: str, default: float) -> float:
				try:
					v = getenv(name)
					return float(v) if v is not None else default
				except Exception:
					return default
			def _geti(name: str, default: int) -> int:
				try:
					v = getenv(name)
					return int(v) if v is not None else default
				except Exception:
					return default
			temp = _getf("HF_TEMPERATURE", 0.7)
			top_p = _getf("HF_TOP_P", 0.9)
			max_new = _geti("HF_MAX_TOKENS", 64)
			prompt = (
				"Rewrite this e-commerce product title to be concise and SEO-friendly.\n"
				"- Keep facts truthful from input; do not invent.\n"
				"- Preserve brand if present.\n"
				"- Add supported high-intent keywords when appropriate (e.g., pure, genuine, 925 sterling silver, AAA+, hypoallergenic, women, gift, classic).\n"
				"- Target ~60-70 characters, Title Case.\n\n"
				f"Brand: {brand or ''}\n"
				f"Specs: {', '.join(specs or [])}\n"
				f"Title: {title}\n"
				"Improved:"
			)
			out = client.text_generation(
				prompt,
				max_new_tokens=max_new,
				temperature=temp,
				top_p=top_p,
				do_sample=True,
			)
			out = (out or "").strip()
			# If model returned identical/empty, keep original
			if out and out.lower() != (title or "").strip().lower():
				return out
		except Exception:
			pass

	# Fallback: OpenAI if configured
	api_key = getenv("OPENAI_API_KEY")
	if api_key and OpenAI is not None:
		try:
			client = OpenAI(api_key=api_key)
			model = getenv("OPENAI_MODEL", "gpt-4o-mini")
			items = [{"title": title, "brand": brand or "", "specs": specs or []}]
			prompt = _build_title_prompt(items)
			resp = client.chat.completions.create(
				model=model,
				messages=[
					{
						"role": "system",
						"content": (
							"Rewrite e-commerce product titles to be concise and SEO-friendly. "
							"Rules: truthful, keep brand, emphasize supported high-intent keywords "
							"('pure', 'genuine', '925 sterling silver', 'AAA+', 'hypoallergenic', "
							"'women', 'gift', 'classic', etc.), ~60-70 chars. "
							"Do not return the input title unchanged—produce a meaningfully improved version."
						),
					},
					{"role": "user", "content": prompt},
				],
				temperature=0.6,
			)
			text = resp.choices[0].message.content or "[]"
			import json, re
			try:
				arr = json.loads(text)
			except Exception:
				m = re.search(r"\[.*\]", text, re.S)
				arr = json.loads(m.group(0)) if m else []
			if isinstance(arr, list) and arr and isinstance(arr[0], str) and arr[0].strip():
				candidate = arr[0].strip()
				if candidate and candidate.lower() != (title or "").strip().lower():
					return candidate
		except Exception:
			pass

	return title


def _force_rewrite(title: str, brand: Optional[str], specs: Optional[List[str]]) -> str:
	"""
	Deterministic fallback: guarantees a changed, concise, SEO-friendly title.
	No external models required.
	"""
	text = (title or "").strip()
	specs = specs or []
	brand_final = (brand or "").strip()

	# Extract key signals
	lower = text.lower()
	keywords: List[str] = []
	def add_kw(kw: str):
		if kw not in keywords:
			keywords.append(kw)

	if "925" in lower or "sterling silver" in lower:
		add_kw("925 Sterling Silver")
	if "hypoallergenic" in lower:
		add_kw("Hypoallergenic")
	if "lab-grown" in lower or "lab grown" in lower:
		add_kw("Lab-Grown")
	if "diamond" in lower:
		add_kw("Diamond")
	if "pearl" in lower:
		add_kw("Pearl")
	if "stud" in lower or "earring" in lower:
		add_kw("Stud Earrings")
	if "14k" in lower:
		add_kw("14K Gold")
	elif "18k" in lower:
		add_kw("18K Gold")
	elif "gold" in lower:
		add_kw("Gold")
	if "rose gold" in lower:
		add_kw("Rose Gold")
	if "white gold" in lower:
		add_kw("White Gold")
	if "yellow gold" in lower:
		add_kw("Yellow Gold")
	if "women" in lower:
		add_kw("for Women")
	if "men" in lower:
		add_kw("for Men")

	# Pull a succinct core from the first 6-8 words of original
	core = " ".join(text.split()[:8])
	parts: List[str] = []
	if brand_final:
		parts.append(brand_final)
	parts.append(core)
	if keywords:
		parts.append(" ".join(keywords))

	out = " ".join(parts).strip()
	out = _to_title_case(out)
	# Trim to about 70 chars
	if len(out) > 72:
		out = out[:72].rstrip(" -–,")
	if out.lower() == text.lower():
		out += " Premium"
	return out


# ---------- NER-based improver (dslim/bert-base-NER) ----------
_NER_PIPE = None

def _get_ner_pipe():
	global _NER_PIPE
	if _NER_PIPE is None and pipeline is not None:
		# Aggregation groups contiguous tokens into entities for easier parsing
		_NER_PIPE = pipeline("token-classification", model="dslim/bert-base-NER", aggregation_strategy="simple")
	return _NER_PIPE


def _improve_with_ner(title: str, brand: Optional[str], specs: Optional[List[str]]) -> str:
	"""
	Use NER to extract salient tokens (ORG/MISC) and combine with rules
	to produce a concise, SEO-friendly, truthful title.
	"""
	ner = _get_ner_pipe()
	if ner is None:
		return title
	text = title.strip()
	ents = ner(text)

	# Gather candidates
	orgs = [e["word"] for e in ents if "ORG" in e.get("entity_group", "")]
	miscs = [e["word"] for e in ents if "MISC" in e.get("entity_group", "")]
	keywords: List[str] = []

	# Brand preference: use provided brand, otherwise ORG entity
	brand_final = (brand or "").strip() or (orgs[0].strip() if orgs else "")

	lower = text.lower()
	def has(any_of: List[str]) -> bool:
		return any(s in lower for s in any_of)

	# Rule-based keyword extraction from original text
	if has(["sterling silver", "925"]):
		keywords.append("925 Sterling Silver")
	if has(["hypoallergenic"]):
		keywords.append("Hypoallergenic")
	if has(["lab-grown", "lab grown"]):
		keywords.append("Lab-Grown")
	if has(["diamond"]):
		keywords.append("Diamond")
	if has(["stud", "earring"]):
		keywords.append("Stud Earrings")
	if has(["gold"]):
		# Try to detect 14k/18k
		if has(["14k"]):
			keywords.append("14K Gold")
		elif has(["18k"]):
			keywords.append("18K Gold")
		else:
			keywords.append("Gold")
	if has(["rose gold"]):
		keywords.append("Rose Gold")
	if has(["white gold"]):
		keywords.append("White Gold")
	if has(["yellow gold"]):
		keywords.append("Yellow Gold")
	if has(["women"]):
		keywords.append("for Women")
	if has(["men"]):
		keywords.append("for Men")

	# Pull a succinct core name from MISC or fallback to original first 5 words
	core = miscs[0] if miscs else " ".join(text.split()[:6])

	parts: List[str] = []
	if brand_final:
		parts.append(brand_final)
	parts.append(core)
	if keywords:
		parts.append(" ".join(dict.fromkeys(keywords)))  # de-dup while keeping order

	improved = " ".join(parts).strip()
	improved = _to_title_case(improved)
	# Keep within ~70 chars if possible
	if len(improved) > 72:
		improved = improved[:72].rstrip(" -–,")
	# Ensure not identical to input
	if improved.lower() == text.lower():
		improved += " Premium"
	return improved


def _to_title_case(s: str) -> str:
	words = s.split()
	def cap(w: str) -> str:
		if w.isupper() and len(w) <= 4:
			return w  # keep acronyms/units as-is, e.g., AAA+, 14K
		return w[:1].upper() + w[1:]
	return " ".join(cap(w) for w in words)


def _update_improved_title_by_link(link: str, improved_title: str) -> None:
	"""
	Update the most recent row for a given product link with the improved title.
	"""
	with sqlite3.connect(_db_path()) as conn:
		conn.execute(
			"""
			UPDATE products
			SET improved_title = ?
			WHERE id = (
				SELECT id FROM products WHERE link = ? ORDER BY id DESC LIMIT 1
			)
			""",
			(improved_title, link),
		)
		conn.commit()


app = create_app()

if __name__ == "__main__":
	app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)


