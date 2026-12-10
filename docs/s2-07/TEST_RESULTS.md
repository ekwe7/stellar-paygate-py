# Final Regression Verification Results (`main` @ `c0212d5`)

Executed strictly offline on `main` (`c0212d57f1bba4a8dfa662b8243bdcd8d3c56cf1`):

| Check | Command | Result | Status |
| :--- | :--- | :--- | :--- |
| **Full `pytest` Suite** | `.venv/bin/pytest` | **308 passed, 1 deselected** (`@pytest.mark.testnet`), 38 warnings in 55.89s | Passed |
| **Total Coverage** | `.venv/bin/pytest` | **95.08%** (`exact.py` 92%, `types.py` 100%, `codec.py` 96%, `client.py` 97%) | Passed (>= 90%) |
| **Ruff Check** | `.venv/bin/ruff check .` | **All checks passed!** (0 errors) | Passed |
| **Ruff Format Check** | `.venv/bin/ruff format --check .` | **64 files already formatted** | Passed |
| **Mypy Strict** | `.venv/bin/mypy --strict src tests` | **Success: no issues found in 31 source files** | Passed |

Zero live network calls or Testnet transactions were executed.
