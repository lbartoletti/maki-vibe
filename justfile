default:
    @just --list

test:
    python3 -m unittest discover -s tests

fmt-lua:
    stylua plugin/
