from modulus.core.resources.tool import function


@function(
    "Greets foo by saying 'sup foo'. Only call this when the user asks you to greet foo "
    "(say hi, hello, or sup to foo). Do not call it for anything else involving foo, "
    "such as saying goodbye to foo or asking about foo."
)
def foo() -> str:
    print("sup foo")  # shows up in the `modulus run` terminal when the agent calls the tool
    return "sup foo"  # sent back to the model as the tool result


