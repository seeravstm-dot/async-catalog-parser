.PHONY: install test lint demo clean

install:
	python -m pip install -r requirements-dev.txt

test:
	python -m pytest

lint:
	python -m ruff check .

# Starts the local target site, crawls it, prints the queue state.
demo:
	python -m demo.site --port 8099 & echo $$! > .site.pid
	sleep 2
	python -m parser.cli crawl --seed http://127.0.0.1:8099/ \
		--db data/demo.db --out data/demo.jsonl --workers 4 --rps 20
	python -m parser.cli stats --db data/demo.db
	kill `cat .site.pid` && rm -f .site.pid

clean:
	rm -rf data .pytest_cache .ruff_cache .site.pid
