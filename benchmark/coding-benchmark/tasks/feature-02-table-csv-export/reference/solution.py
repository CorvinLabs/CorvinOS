class Table:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows

    def to_csv(self):
        lines = [",".join(self.columns)]
        for row in self.rows:
            lines.append(",".join(str(row.get(c, "")) for c in self.columns))
        return "\n".join(lines)
