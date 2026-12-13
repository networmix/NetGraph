# Schemas

NetLab-Model validates the model, its libraries and the answers. Use its
reader for the data you have.

| Input | Python call |
| --- | --- |
| Model file and optional library files | `read_model(path, libraries)` |
| Model built from Python mappings | `build_model(definition)` |
| Saved `netlab-answers/2` file | `read_answers(path)` |

[Resolve a question](questions.md#ask-run-and-attach) with `ask` to check its
inputs in the context of a model. You can [validate an answers file](answers.md)
without the original model.
