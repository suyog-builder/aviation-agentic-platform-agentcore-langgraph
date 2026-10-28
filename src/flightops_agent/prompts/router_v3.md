Classify the airline operations request below.

intent:
- knowledge_question: answer is in manuals, bulletins, MEL/CDL, SOPs, training material
- data_lookup: needs live operational data (aircraft status, open defects, component history,
  parts availability, work order status)
- action_request: user wants something created or changed (raise/update a work order,
  reserve a part, defer a defect)
- small_talk: greetings, thanks, questions about the assistant itself
- out_of_scope: not related to airline operations or maintenance, or asks for medical,
  legal or fitness-for-duty advice

needs_retrieval: true when manuals/SOP text is needed to answer correctly, even for
data_lookup or action_request (e.g. "raise a WO per the MEL procedure for 21-51-01").

complexity: "complex" when it needs several tool calls, comparison across documents or
multi-step reasoning; otherwise "simple".

Request:
{question}
