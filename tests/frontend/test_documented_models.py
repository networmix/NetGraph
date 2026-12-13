"""The documented model questions print their stated answers."""

from pathlib import Path

from netlab_model import ask, attach, model_cost, read_model, select

from ngraph import Outputs
from ngraph.frontend import run
from tests.frontend.test_fields_cases import _given_answer

FIXTURES = Path(__file__).parent / "fixtures" / "documentation"


def test_three_node(capsys):
    model = read_model(FIXTURES.parent / "three_node.yaml")
    request = ask(model, "fit")
    answer = attach(model, request, run(request))
    delivered = answer.studies[0].value("delivered", 0)
    lost = answer.studies[0].value("lost_capacity", 0)
    print(delivered, lost, answer.rate_unit)
    assert (
        capsys.readouterr().out
        == """[8] [1] Gb/s
"""
    )


def test_physical(capsys):
    model = read_model(FIXTURES / "physical.yaml")
    links = model.links
    rows = range(len(links))
    print(
        links.effective("capacity").value.decode(rows),
    )
    answer = attach(model, request := ask(model, "fit"), run(request))
    study = answer.studies[0]
    for case in range(len(study.chances)):
        down = links.address(study.cases.links.targets_at(case))
        print(
            case,
            down,
            study.value("delivered", case),
            study.value("lost_capacity", case),
        )
    assert (
        capsys.readouterr().out
        == """[100, 75]
0 [] [150] [0]
1 ['main'] [25] [125]
"""
    )


def test_demands(capsys):
    model = read_model(FIXTURES / "demands.yaml")
    request = ask(model, "fit")
    study = attach(model, request, run(request)).studies[0]
    print(model.demands.address(request.demands.rows))
    for quantity in ("offered", "delivered", "lost_capacity"):
        print(quantity, study.value(quantity, 0))
    assert (
        capsys.readouterr().out
        == """['gold/pairs', 'bulk/b']
offered [10, 8]
delivered [7, 5]
lost_capacity [3, 3]
"""
    )


def test_failures(capsys):
    model = read_model(FIXTURES / "failures.yaml")
    request = ask(model, "fit")
    for study in attach(model, request, run(request)).studies:
        for case, chance in enumerate(study.chances):
            down = model.links.address(study.cases.links.targets_at(case))
            print(
                study.name,
                case,
                chance,
                down,
                study.value("delivered", case),
            )
    assert (
        capsys.readouterr().out
        == """any-link 0 0 [] [6]
any-link 1 1/3 ['ab'] [6]
any-link 2 1/3 ['ac'] [10]
any-link 3 1/3 ['bc'] [6]
flaky 0 81/100 [] [6]
flaky 1 9/100 ['ab'] [6]
flaky 2 1/100 ['ab', 'ac'] [0]
flaky 3 9/100 ['ac'] [10]
planned 0 0 [] [6]
planned 1 3/4 ['ab'] [6]
planned 2 1/4 ['ab', 'bc'] [6]
"""
    )


def test_questions(capsys):
    model = read_model(FIXTURES / "questions.yaml")
    answers = {}
    for name in ("flow", "each"):
        request = ask(model, name)
        answers[name] = attach(model, request, run(request))
    study = answers["each"].studies[0]
    print(
        answers["flow"].studies[0].value("flow", 0),
        study.pairs,
        study.value("flow", 0),
    )
    # The placement consumer reads the known cut from the external solver.
    answers["most"] = _given_answer(model, "most", 3)
    print(answers["most"].scalar)
    request = ask(model, "scaled", answers=answers)
    print(attach(model, request, run(request)).studies[0].value("delivered", 0))
    assert (
        capsys.readouterr().out
        == """[7] ((('a',), ('d',)), (('b',), ('d',))) [7, 7]
3
[6]
"""
    )


def test_requirements(capsys):
    model = read_model(FIXTURES / "requirements.yaml")
    request = ask(model, "survive-one-cut")
    answer = attach(model, request, run(request))
    print(
        answer.verdict,
        [(violation.study, violation.case) for violation in answer.violating],
    )
    study = answer.studies[0]
    for case in range(len(study.chances)):
        lost = [study.value(name, case) for name in ("lost_capacity", "lost_path")]
        print(case, model.links.address(study.cases.links.targets_at(case)), lost)
    assert (
        capsys.readouterr().out
        == """violated [('any-link', 3)]
0 [] [[1], [0]]
1 ['ab-large'] [[5], [0]]
2 ['ab-small'] [[3], [0]]
3 ['bc'] [[0], [9]]
"""
    )


def test_cost(capsys):
    model = read_model(FIXTURES / "cost.yaml")
    cost = model_cost(model)
    print(cost.capex, cost.power, cost.power_max)
    for row in cost.rows:
        print(row.level, repr(row.path), row.platform_capex, row.optics_capex)
    assert (
        capsys.readouterr().out
        == """93600 1008 1310
0 '' 80000 1600
1 'site1' 40000 800
1 'site2' 40000 800
2 'site1/r' 40000 800
2 'site2/r' 40000 800
2 'site2/spare' 0 0
"""
    )


def test_units(capsys):
    model = read_model(FIXTURES / "units.yaml")
    print(
        model.units.rate.value,
        model.units.length.value,
        model.physical.column("length").decode(model.physical.rows(("span",))),
    )
    request = ask(model, "fit")
    answer = attach(model, request, run(request))
    print(answer.rate_unit, answer.q, answer.studies[0].value("delivered", 0))
    assert (
        capsys.readouterr().out
        == """Mb/s m [800]
Mb/s 1 [2]
"""
    )


def test_placement(capsys):
    model = read_model(FIXTURES / "placement.yaml")
    request = ask(model, "fit")
    study = attach(model, request, run(request, outputs=Outputs(loads=True))).studies[0]
    print(model.demands.address(request.demands.rows))
    for name in ("offered", "delivered", "lost_capacity", "lost_path", "excused"):
        print(name, study.value(name, 0))
    print(
        [study.account(name) for name in ("declared", "resolved", "discarded")],
        study.discard_reasons,
    )
    rows = select(model, {"links": ["ab-small", "ab-large", "bc"]}).rows
    print(model.links.address(rows), study.loads(0, rows))
    assert (
        capsys.readouterr().out
        == """['aa', 'ac']
offered [0, 9]
delivered [0, 8]
lost_capacity [0, 1]
lost_path [0, 0]
excused [0, 0]
[[1, 9], [0, 9], [1, 0]] ('self_pair', None)
['ab-large', 'ab-small', 'bc'] [{0: 4, 1: 0}, {0: 4, 1: 0}, {1: 8, 2: 0}]
"""
    )
