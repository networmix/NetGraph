# Schemas

NetGraph defines no file format of its own. NetLab-Model validates models,
libraries and answers when it reads them:

| Input | Python call |
| --- | --- |
| Model file and optional library files | `read_model(path, libraries)` |
| Model built from Python mappings | `build_model(definition)` |
| Saved answers file | `read_answers(path)` |

A valid model can still contain a question that cannot be answered.
[`ask`](questions.md#ask-run-and-attach) checks a question against its model.
An [answers file](answers.md) can be read without the model it came from.
