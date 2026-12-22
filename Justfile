# Wurstlpedia (Hugo)

dev:
    hugo server -D --disableFastRender

build:
    hugo --gc --minify
    uv run python3 -m pagefind --site public

new slug:
    hugo new content artikel/{{slug}}/index.md

clean:
    rm -rf public resources
