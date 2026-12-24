# coact.shipped_code

What a published server needs of the code its tools live in.

A scaffold names its tools as `'module:function'` refs, which the machine that runs it
must be able to import. [`plan_code()`](#coact.shipped_code.plan_code) says, for each top-level module of the refs, how
it gets there:

- part of the standard library: nothing to do;
- an installed release: a line for `requirements.txt`;
- code of your own (an editable install, a folder on the path, a single file): a copy
  under [`CODE_DIR`](#coact.shipped_code.CODE_DIR). All modules its distribution lists go along (of one that lists
  none, the packages and `.py` modules beside the code are named in a warning, except
  tests, docs, scripts and the like), and so do the dependencies it declares: as
  requirements, or as copies when they are editable too;
- not found: a warning.

The plan lists every file, so a dry run says what a real one does; [`copy_code()`](#coact.shipped_code.copy_code) makes
the copies. Nothing is imported on the way.

### Module Attributes

| [`CODE_DIR`](#coact.shipped_code.CODE_DIR)   | The folder of a scaffold that holds the copies.         |
|-------------------------------------------------------------|---------------------------------------------------------|
| [`WRITTEN`](#coact.shipped_code.WRITTEN)    | the names a publish wrote, which the next one replaces. |
| [`RESERVED`](#coact.shipped_code.RESERVED)   | Top-level names that the scaffold itself uses.          |

### Functions

| [`check_free`](#coact.shipped_code.check_free)(plan, dest)   | Raise when a copy has the name of something that no publish put there.   |
|---------------------------------------------------------------------------|--------------------------------------------------------------------------|
| [`copy_code`](#coact.shipped_code.copy_code)(plan, dest)    | Make the copies of `plan` in `dest / CODE_DIR`.                          |
| [`plan_code`](#coact.shipped_code.plan_code)(refs)          | The requirements and the copies that make `refs` importable elsewhere.   |

### Classes

| [`CodePlan`](#coact.shipped_code.CodePlan)([requirements, copies, warnings, ...])   | How the code behind some refs reaches the server: see [`plan_code()`](#coact.shipped_code.plan_code).   |
|----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------|

### coact.shipped_code.CODE_DIR *= 'packages'*

The folder of a scaffold that holds the copies.

### *class* coact.shipped_code.CodePlan(requirements=list(), copies=dict(), warnings=list(), look_at=list())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

How the code behind some refs reaches the server: see [`plan_code()`](#coact.shipped_code.plan_code).

#### copies *: [dict](https://docs.python.org/3/builtins/stdtypes.html#dict)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [Path](https://docs.python.org/3/library/pathlib.html#pathlib.Path)]*

The files to copy, by their path under [`CODE_DIR`](#coact.shipped_code.CODE_DIR).

#### look_at *: [list](https://docs.python.org/3/builtins/stdtypes.html#list)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

The copies that are not Python source, to look at before they are deployed.

#### modules()

What is copied: each top-level name with its number of files.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`int`](https://docs.python.org/3/builtins/functions.html#int)]

### coact.shipped_code.RESERVED *= {'server'}*

Top-level names that the scaffold itself uses.

### coact.shipped_code.WRITTEN *= '.written-by-coact.json'*

the names a publish wrote, which the next one replaces.

* **Type:**
  Beside the copies

### coact.shipped_code.check_free(plan, dest)

Raise when a copy has the name of something that no publish put there.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### coact.shipped_code.copy_code(plan, dest)

Make the copies of `plan` in `dest / CODE_DIR`.

They replace what an earlier publish wrote there, also when the plan has none. What
somebody else put there stays; see [`check_free()`](#coact.shipped_code.check_free). After a failure
all is as it was, or the error names the folder that holds the earlier copies.

* **Return type:**
  [`None`](https://docs.python.org/3/builtins/constants.html#None)

### coact.shipped_code.plan_code(refs)

The requirements and the copies that make `refs` importable elsewhere.

```pycon
>>> plan_code(['os.path:basename'])
CodePlan(requirements=[], copies={}, warnings=[], look_at=[])
>>> plan_code(['no_such_module_here:f']).warnings[0]
"'no_such_module_here' was not found: add what provides it to requirements.txt"
```

* **Return type:**
  [`CodePlan`](#coact.shipped_code.CodePlan)
