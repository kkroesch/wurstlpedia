# Wurstlpedia (Hugo)

dev:
    hugo server -D --disableFastRender

build:
    hugo --gc --minify

new slug:
    hugo new content artikel/{{slug}}/index.md

clean:
    rm -rf public resources
