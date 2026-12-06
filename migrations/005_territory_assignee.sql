-- Who runs a territory. Free text: the customer's own names, not a user account.
ALTER TABLE territory ADD COLUMN assignee text;
