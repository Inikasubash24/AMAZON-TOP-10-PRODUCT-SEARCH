## Amazon Top 10 Product Finder (Flask + SerpAPI)

A simple Python/Flask web app that lets users enter a product name and view the top 10 Amazon results (title, price, rating, image, and links). It uses SerpAPI's Amazon engine to avoid being blocked by Amazon and to comply with robots and anti-bot protections.

### Why SerpAPI?
Directly scraping Amazon pages is unstable and commonly blocked. SerpAPI provides a reliable Amazon search API with structured data, rate limiting, and anti-blocking handled on their side. You just need an API key.

### Prerequisites
- Python 3.9+
- A SerpAPI API key (create a free key from `https://serpapi.com`)

### Setup
1. Create and activate a virtual environment (recommended):

```bash
python -m venv .venv
. .venv/Scripts/activate  # on Windows Git Bash/PowerShell
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Configure environment variables:

Create a file named `.env` in the project root with:

```bash
SERPAPI_API_KEY=your_serpapi_key_here
FLASK_SECRET_KEY=replace_with_random_string
# Optional localization for Amazon searches
AMAZON_DOMAIN=amazon.com
AMAZON_GL=us
AMAZON_HL=en
PORT=5000
```

4. Run the app:

```bash
python app.py
```

Open `http://localhost:5000` and search for a product.

### Notes
- You can change the Amazon locale via `AMAZON_DOMAIN`, `AMAZON_GL`, and `AMAZON_HL`.
- This project is for educational/demo purposes. Ensure you comply with SerpAPI's and Amazon's terms.



