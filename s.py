import sqlite3
con=sqlite3.connect("products.db"); c=con.cursor()
for r in c.execute("SELECT id,query,title,price,rating FROM products ORDER BY id DESC LIMIT 20"):
  print(r)
con.close()