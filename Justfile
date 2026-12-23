# Wurstlpedia (Hugo)

dev:
    hugo
    uv run python3 -m pagefind --site public --serve
    hugo server -D --disableFastRender

build:
    hugo --gc --minify
    uv run python3 -m pagefind --site public

new slug:
    hugo new content artikel/{{slug}}/index.md

clean:
    rm -rf public resources

fetch article category="common":
    uv run --group fetch fetch_wiki.py "{{article}}" -s {{category}}

serve:
    caddy run

history:
    uv run history.py
