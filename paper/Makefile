# make        regenerate numbers, tables and figures from results/, then build build/main.pdf
# make arxiv  also write build/arxiv.tar.gz (sources, generated files and main.bbl)
PYTHON ?= python
TECTONIC := $(shell command -v tectonic 2>/dev/null)

.PHONY: all generated pdf arxiv clean

all: pdf

generated:
	$(PYTHON) make_figures.py --results results --out generated

pdf: generated
	mkdir -p build
ifdef TECTONIC
	tectonic --keep-intermediates --keep-logs --outdir build main.tex
else
	latexmk -pdf -interaction=nonstopmode -halt-on-error -outdir=build main.tex
endif
	@! grep -E "(Reference|Citation).*undefined|There were undefined" build/main.log

arxiv: pdf
	rm -f build/arxiv.tar.gz
	tar -czf build/arxiv.tar.gz main.tex refs.bib sections generated -C build main.bbl
	@echo build/arxiv.tar.gz

clean:
	rm -rf build generated
