from .cli import main

if __name__ == "__main__":  # the worker processes import this file too: only the first one runs it
    main()
