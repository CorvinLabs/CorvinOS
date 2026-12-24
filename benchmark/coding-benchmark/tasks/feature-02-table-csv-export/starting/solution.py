class Table:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows

    def to_csv(self):
        raise NotImplementedError
