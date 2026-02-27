import utils
import pandas as pd
# dataset = utils.build_wesad_eda_dataset_parquet()

df = pd.read_parquet(path="./wesad_eda_dataset.parquet")

print(df.columns)