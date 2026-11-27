# RCA — Deploy run cdfa6903-3ec7-4aa6-94a4-fec89dceed3a (maq-assistencia)

## Summary
The redeploy failed at the **deploy (deploy_k8s)** step. The newly-built image's backend
**crashes on startup** with a Python `SyntaxError`, so the pod never becomes ready →
`CrashLoopBackOff (early), restarts=3, lastExit=1/Error`. nginx then sees the backend
refuse connections (`connect() failed (111: Connection refused) ... /health`) and shuts down.

The previous run (2422402e...) is still live and serving traffic on
https://maq-assistencia.emergent.host — this failed run was never promoted.

## Root cause (proven)
`backend/routes_module.py` contains a `continue` statement that is **not inside a loop**.

Crash trace from the failed pod:
```
SyntaxError: 'continue' not properly in loop
    continue
  File "/app/backend/routes_module.py", line 957
  (imported from) File "/app/backend/server.py", line 3552, in <module>
```

Reproduced in an isolated sandbox against this run's exact source:
```
$ python3 -m py_compile backend/routes_module.py
  File ".../backend/routes_module.py", line 957
    continue
    ^^^^^^^^
SyntaxError: 'continue' not properly in loop
EXIT=1
```

Code context (lines ~943–964): the `continue` statements live directly inside an
`if item.source == "manual_confirmed":` block:
```python
    if item.source == "manual_confirmed":
        ...
        if not parts["city"] or not parts["state"]:
            rejected.append({... "reason": "faltando_cidade_ou_uf"})
            continue          # <-- line 957: no enclosing for/while
        if not parts["street"] or not parts["number"]:
            rejected.append({... "reason": "faltando_logradouro_ou_numero"})
            continue          # <-- same problem
```
A stray `parts = _address_parts(o)` referencing a loop variable `o` just above suggests
the enclosing `for o in <items>:` loop header was removed/corrupted during an edit, leaving
these `continue` statements orphaned at function scope. Python rejects the whole module at
import time, which kills `server.py` (it does `from routes_module import router`), which
kills uvicorn, which kills the pod.

## Fix (Code — E1 to apply)
Restore the loop that these `continue` statements belong to in
`backend/routes_module.py` around line 943–964. Either:
- Re-add the missing `for` loop header (e.g. `for item in <payload items>:`) so the
  `manual_confirmed` block and its `continue`s are correctly inside the iteration, **or**
- If no loop is intended, replace each `continue` with the correct control flow (e.g.
  append to `rejected` and `return`/skip without `continue`).

Validation: `python3 -m py_compile backend/routes_module.py` must exit 0 before redeploy.
After the source fix lands, retrigger the deploy.

## Not the cause
- Not a manifest/template issue (build image succeeded; crash is in user source at runtime).
- Not secrets (env loaded fine — logs show "Environment Configuration", "Supabase DB adapter
  initialized", "Telecontrol scrapers loaded"; crash is a syntax error on import).
- Not tier/OOM (exit 1 SyntaxError, not OOMKilled/137).
