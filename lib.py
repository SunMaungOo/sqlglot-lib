from sqlglot import parse_one,exp,optimizer,parse
from sqlglot.optimizer import traverse_scope,Scope
from sqlglot.optimizer.scope import build_scope
from typing import Set,Dict,List,Tuple,Optional,FrozenSet
from sqlglot.expressions import Expression
import re
from dataclasses import dataclass
from sqlglot.schema import MappingSchema
from collections import defaultdict

@dataclass(frozen=True)
class MetadataObject:
    schema:str
    name:str
    columns:List[str]

@dataclass(frozen=True)
class Metadata:
    host:str
    database:str
    objects:List[MetadataObject]

@dataclass(frozen=True)
class ColumnLineage:
    #schema.table format
    source_table:str
    source_column:str
    target_table:Optional[str]
    target_column:str 
    # raw sql expression if it is compute column
    compute_column:Optional[str] 

@dataclass(frozen=True)
class DmlSources:
    tables:Dict[str,str]
    derived:Dict[str,Expression]
    ctes:Dict[str,Expression]

# OPENROWSET(BULK 'path' , ...)

OPENROWSET_BULK_PATTERN = re.compile(r"\bOPENROWSET\s*\(\s*BULK\b",re.IGNORECASE)

INSERT_EXEC_MARKER = "__insert_exec__"

INSERT_EXEC_PATTERN = re.compile(
    r"(\bINSERT\s+(?:INTO\s+)?(?:\[[^\]]+\]|[^\s(;\[])+\s*(?:\([^)]*\))?)\s*\bEXEC(?:UTE)?\b[^;]*(?=;)",
    re.IGNORECASE)

def parse_tsql(sql:str)->List[Expression]:
    """

    Parse tsql for statement that sqlglot cannot parse.

    Change 
    
    1. OPENROWSET(BULK 'path',...)  -> OPENROWSET_BULK('path',...) , the path is reported as source
    2. INSERT INTO t(c1,c2) EXEC proc; -> parse it as INSERT INTO t(c1,c2) SELECT NULL; The statement can be replace with SELECT NULL (without source) because 
    we cannot actually know the source table of EXEC proc.The statement must end with end ";" (semi comma)
    
    """
    sql = OPENROWSET_BULK_PATTERN.sub("OPENROWSET_BULK(",sql)

    sql = INSERT_EXEC_PATTERN.sub(r"\1 SELECT NULL AS " + INSERT_EXEC_MARKER,sql)

    return parse(sql,dialect="tsql")

def find_base_tables(ast:Expression,exclude:Optional[List[Expression]]=None)->Set[str]:
    """
    exclude = table nodes (compared by identity) which must not be counted as a source table
    """
    
    ctes:Set[str] = set()

    tables:Set[str] = set()

    excluded_ids:Set[int] = {id(node) for node in (exclude or [])}

    for cte in ast.find_all(exp.CTE):
        ctes.add(cte.alias_or_name)

    for table in ast.find_all(exp.Table):

        if id(table) in excluded_ids:
            continue

        #ignore if the table is the cte
        if table.name not in ctes:

            table_name = internal_get_table_name(table)

            #table valued function such as OPENQUERY(...) has no physical table name
            if table_name:
                tables.add(table_name)

    return tables

def find_cte_dependencies(ast:Expression)->Dict[str,List[str]]:
    """
    key = cte name
    values = list of table name and cte used in the key "cte"
    """
    dependencies = dict()

    for cte in ast.find_all(exp.CTE):

        dependencies[cte.alias_or_name] = []

        #get the sql statement used in the cte

        query = cte.this.sql()

        for table in parse_one(query).find_all(exp.Table):
            dependencies[cte.alias_or_name].append(internal_get_table_name(table))

    return dependencies

def find_table_relationship(ast:Expression)->List[Tuple[str,str]]:
    """
    Find how the table are linked , joined together

    first item = FROM table
    second item = table that from table is joined to
    """

    relationships:List[Tuple[str,str]] = list()

    for join_stm in ast.find_all(exp.Join):
        joined_tables = find_base_tables(join_stm)

        #the join may be on a table valued function (CROSS APPLY dbo.func(...)) which is not a physical table
        if len(joined_tables)==0:
            continue

        joined_table = joined_tables.pop()

        for from_stm in join_stm.parent_select.find_all(exp.From):

            from_table = internal_get_table_name(from_stm)

            #from_table = from_stm.name

            relationships.append((from_table,joined_table))

    return relationships

def qualify_columns(expression:Expression, schema:str):
    try:      
        expression = optimizer.qualify_tables.qualify_tables(expression)
        expression = optimizer.isolate_table_selects.isolate_table_selects(expression)
        expression = optimizer.qualify_columns.qualify_columns(expression, schema)

    except Exception as e:
        pass  
 
    return expression

def find_physical_column(ast:Expression)->List[Tuple[str,str]]:
    """
    Return List of tuple

    The first item of tuple is the table name and the second item of tuple is column name
    """

    """
    SELECT id
    FROM foo

    Change the above id column to foo.id 
    """
    ast = qualify_columns(ast,schema=None)

    physical_columns:List[Tuple[str,str]] = list()

    for scope in traverse_scope(ast):
         for column in scope.columns:
            if isinstance(scope.sources.get(column.table),exp.Table):
                physical_columns.append((scope.sources.get(column.table).name , column.name))

    return physical_columns


def find_column_lineage(ast:Expression,metadata:Metadata,dialect="tsql")->List[List[ColumnLineage]]:

    if internal_is_insert_exec(ast):
        return list()

    schema_mapping = internal_get_schema_mapping(metadata=metadata)

    lineage:List[List[ColumnLineage]] = list()

    try:

        ast = optimizer.qualify_tables.qualify_tables(ast, dialect=dialect)
        ast = optimizer.qualify_columns.qualify_columns(ast, schema_mapping, dialect=dialect, infer_schema=True)
        
    except Exception:
        pass
    
    if internal_is_merge(ast):
        lineage.append(internal_find_merge_column_lineage(ast=ast)) 
    elif internal_is_insert_into(ast):
        lineage.append(internal_find_insert_into_column_lineage(ast=ast))
    elif ast.find(exp.Update):
        lineage.append(internal_find_update_column_lineage(ast=ast))
    elif internal_is_branch(ast):
        lineage = internal_find_branch_column_lineage(ast=ast,\
                                                    metadata=metadata,\
                                                    dialect=dialect)
    elif internal_is_contain_select(ast=ast):
        lineage.append(internal_find_select_column_lineage(ast=ast))


    return lineage

def find_ambiguous_column_lineage(column_lineage:List[ColumnLineage])->Dict[str,List[ColumnLineage]]:
    """
    Ambiguous column = column lineage which goes to same target column from different source table

    key = target column

    """

    # Same column from different source system goes to same non-compute target column of the target 

    non_compute_columns = [lineage for lineage in column_lineage\
                           if lineage.compute_column is None]
    
    grouped:Dict[str,List[ColumnLineage]] = defaultdict(list)

    for lineage in non_compute_columns:
        grouped[lineage.target_table].append(lineage)

    return {
        key: value\
        for key, value in grouped.items()\
        if len(value) > 1
    }

def internal_find_branch_column_lineage(ast:Expression,\
                                        metadata:Metadata,\
                                        dialect:str)->List[List[ColumnLineage]]:

    output:List[List[ColumnLineage]] = list()

    if_block = ast.find(exp.IfBlock)

    while_block = ast.find(exp.WhileBlock)

    if if_block is None and\
        while_block is None:
        return list()
    
    if if_block is not None:

        if "true" in if_block.args\
            and if_block.args["true"]:

            for expression in if_block.args["true"].expressions:
                output.extend(find_column_lineage(ast=expression,\
                                                metadata=metadata,\
                                                dialect=dialect))

        if "false" in if_block.args\
            and if_block.args["false"]:

            for expression in if_block.args["false"].expressions:
                output.extend(find_column_lineage(ast=expression,\
                                            metadata=metadata,\
                                            dialect=dialect))

    elif while_block is not None:
        for expression in while_block.args["body"].expressions:
            output.extend(find_column_lineage(ast=expression,\
                                            metadata=metadata,\
                                            dialect=dialect))
    
    return output

def internal_find_update_column_lineage(ast:Expression)->List[ColumnLineage]:
    
    # ast = update node

    lineage:List[ColumnLineage] = list()

    target_table = internal_find_update_node_table_name(ast=ast)

    if target_table is None:
        return list()
    
    sources = internal_find_dml_sources(ast=ast,target_table=target_table)
    for node in ast.expressions:

        if not isinstance(node,exp.EQ):
            continue
        
        equal_node = node
        
        update_left_side = equal_node.left

        update_right_side = equal_node.right

        if not isinstance(update_left_side,exp.Column):
            continue

        target_column = update_left_side.name

        for column in update_right_side.find_all(exp.Column):

            for source_table,source_column,derived_by in internal_resolve_dml_column(column=column,sources=sources):

                transformation = None

                if not isinstance(update_right_side,exp.Column):
                    transformation = update_right_side.sql()
                elif derived_by is not None:
                    transformation = derived_by

                lineage.append(
                    ColumnLineage(
                        source_table=source_table,
                        source_column=source_column,
                        target_table=target_table,
                        target_column=target_column,
                        compute_column=transformation
                    )
                )
             
    return lineage

def internal_find_merge_column_lineage(ast:Expression)->List[ColumnLineage]:

    # ast = Merge

    lineage:List[ColumnLineage] = list()

    if not ast.find(exp.Merge):
        return list()

    merge_node = ast

    target_table = internal_get_table_name(merge_node.this)

    sources = internal_find_dml_sources(ast=ast,target_table=target_table)

    for when_node in merge_node.find_all(exp.When):

        then_node = when_node.args.get("then")

        if then_node is None:
            continue

        if not (isinstance(then_node,exp.Update) or\
        isinstance(then_node,exp.Insert)):
            continue
        
        # WHEN MATCHED THEN UPDATE SET ... = ...

        if isinstance(then_node,exp.Update):

            for equal_node in then_node.find_all(exp.EQ):

                update_left_side = equal_node.left

                update_right_side = equal_node.right

                if not isinstance(update_left_side,exp.Column):
                    continue

                target_column = update_left_side.name

                transformation = None

                if not internal_is_direct_column_mapping(update_right_side):
                    transformation = update_right_side.sql()

                for column in update_right_side.find_all(exp.Column):

                    for source_table,source_column,derived_by in internal_resolve_dml_column(column=column,sources=sources):

                        lineage.append(
                            ColumnLineage(
                                source_table=source_table,
                                source_column=source_column,
                                target_table=target_table,
                                target_column=target_column,
                                compute_column=transformation if transformation is not None else derived_by
                            )
                        )

        # WHEN NOT MATCHED THEN INSERT (...) VALUES (...)

        elif isinstance(then_node,exp.Insert):

            target_columns = [column.name for column in then_node.this.expressions]

            source_column_expressions = then_node.expression

            for target_column,source_column_expression in zip(target_columns,source_column_expressions):

                transformation = None

                if not internal_is_direct_column_mapping(source_column_expression):
                    transformation = source_column_expression.sql()

                for column in source_column_expression.find_all(exp.Column):

                    for source_table,source_column,derived_by in internal_resolve_dml_column(column=column,sources=sources):

                        lineage.append(
                            ColumnLineage(
                                source_table=source_table,
                                source_column=source_column,
                                target_table=target_table,
                                target_column=target_column,
                                compute_column=transformation if transformation is not None else derived_by
                            )
                        )

            
    return lineage

def internal_find_insert_into_column_lineage(ast:Expression)->List[ColumnLineage]:
    
    lineage:List[ColumnLineage] = list()

    # ast = insert node

    insert_table_name = internal_find_insert_into_node_table_name(ast=ast)

    if insert_table_name is None:
        return list()
    
    target_columns:List[str] = list()

    if isinstance(ast.this,exp.Schema):

        schema_node = ast.this

        # get the column name from INSERT INTO foo(c1,c2)

        target_columns = [column.name for column in schema_node.find_all(exp.Identifier)]

    if len(target_columns)==0:
        return list()

    select_statement = ast.find(exp.Select)

    if select_statement is None:
        return list()

    for index,expression in enumerate(select_statement):

        target_column = internal_get_output_alias_or_column(expression)

        if index<len(target_columns):
            target_column = target_columns[index]

        for scope in traverse_scope(select_statement):

            for source_table,source_column,derived_by in internal_get_source_column_detail(node=expression,scope=scope):

                transformation = None

                if not internal_is_direct_column_mapping(expression):
                    transformation = expression.sql()
                elif derived_by is not None:
                    transformation = derived_by

                lineage.append(
                    ColumnLineage(
                        source_table=source_table,
                        source_column=source_column,
                        target_table=insert_table_name,
                        target_column=target_column,
                        compute_column=transformation
                    )
                )
    
    return lineage

def internal_find_select_column_lineage(ast:Expression)->List[ColumnLineage]:
    """
    Handle simple select , select into , create table as select (CTAS)
    """

    lineage:List[ColumnLineage] = list()

    target_statement = find_source_target_table(ast=ast)

    target_table = None
    
    if len(target_statement)>0:

        targets = target_statement[0][1]

        if len(targets)>0:
            target_table = targets[0]
 
    for scope in traverse_scope(expression=ast):
        
        select = scope.expression

        if not isinstance(select, exp.Select):
            continue

        for alias_or_column in select.expressions:
            
            target_column = internal_get_output_alias_or_column(node=alias_or_column)

            for source_table,source_column,derived_by in internal_get_source_column_detail(node=alias_or_column,scope=scope):
                
                transformation = None

                if not internal_is_direct_column_mapping(alias_or_column):
                    transformation = alias_or_column.sql()
                elif derived_by is not None:
                    transformation = derived_by

                lineage.append(
                    ColumnLineage(
                        source_table=source_table,
                        source_column=source_column,
                        target_table=target_table,
                        target_column=target_column,
                        compute_column=transformation
                    )
                )

    return lineage

def internal_is_direct_column_mapping(node:Expression)->bool:

    inner = node 

    if isinstance(node,exp.Alias):
        inner = node.this

    return isinstance(inner,exp.Column)

def internal_get_schema_mapping(metadata:Metadata)->MappingSchema:

    database_mapping:dict = {}

    for obj in metadata.objects:

        # sqlglot rejects a table without column

        if len(obj.columns)==0:
            continue

        if obj.schema not in database_mapping:
            database_mapping[obj.schema] = {}
        
        database_mapping[obj.schema][obj.name] = {
            column:"UNKNOWN"
            for column in obj.columns
        }

    # sqlglot rejects an empty database

    if len(database_mapping)==0:
        return MappingSchema()

    return MappingSchema({metadata.database:database_mapping})

def internal_get_output_alias_or_column(node:Expression)->str:
    """
    Get column name or alias name of the node
    """
    if isinstance(node,exp.Alias):
        return node.alias
    elif isinstance(node,exp.Column):
        return node.name
    
    # for unidentified expression like SUM(...) , COUNT(...),...

    return node.sql()

def internal_get_source_column(node:Expression,scope:Scope)->List[Tuple[str,str]]:
    """
    Get the List[(table excluding CTE,column)].
    """
    return [
        (table,column)
        for table,column,_ in internal_get_source_column_detail(node=node,scope=scope)
    ]


def internal_get_source_column_detail(node:Expression,scope:Scope)->List[Tuple[str,str,Optional[str]]]:
    """
    same as internal_get_source_column function but it have additional derived_by.

    derived_by = is the SQL of table valued function like CROSS APPPLY or SUM() function
                 Return None if the column is just normal column of the table
    """

    result:List[Tuple[str,str,Optional[str]]] = list()

    search_node:Expression = node

    if isinstance(node,exp.Alias):
        search_node = node.this
    
    for column in search_node.find_all(exp.Column):
        
        # get the table back from column (this work because the the table name are qualify) (column is in table.column format)

        result.extend(internal_resolve_scope_column(column=column,scope=scope))

    return result

def internal_resolve_scope_column(column:exp.Column,\
                                  scope:Scope,\
                                  follow_scopes:bool=False,\
                                  ctes:Optional[Dict[str,Expression]]=None,\
                                  path:FrozenSet[Tuple[int,int]]=frozenset())->List[Tuple[str,str,Optional[str]]]:
    """
    get the physical (table,column,dervided_by) of a column of the scope
    """

    table_alias = column.table

    # if we cannot tell which table the column belong to, we can only guess the table name safely when there is single table

    if table_alias=="":

        if len(scope.selected_sources)!=1:
            return list()

        table_alias = next(iter(scope.selected_sources))

        single_source = scope.sources.get(table_alias)

        if isinstance(single_source,exp.Table) and single_source.args.get("pivots"):
            return internal_get_pivot_column(column=column,\
                                             table=single_source,\
                                             pivot=single_source.args["pivots"][-1])

    source = scope.sources.get(table_alias)

    if source is None:

        pivot_source = internal_find_pivot_source(table_alias=table_alias,scope=scope)

        if pivot_source is None:
            return list()

        return internal_get_pivot_column(column=column,\
                                         table=pivot_source[0],\
                                         pivot=pivot_source[1])

    # the table is the reference to a CTE in UPDATE and MERGE statement
    if isinstance(source,exp.Table):
        
        if ctes is not None and not source.args.get("db") \
            and source.name in ctes:

            return internal_trace_query_column(query=ctes[source.name],\
                                               column_name=column.name,\
                                               ctes=ctes,\
                                               path=path)

        table_name = internal_get_table_name(source)

        # table valued function has no physical table name

        if table_name=="":
            return list()

        return [(table_name,column.name,None)]
    
    if isinstance(source,Scope):

        lateral = source.expression

        if isinstance(lateral,exp.Lateral) and\
            lateral.this is not None and\
            not isinstance(lateral.this,exp.Subquery):

            derived_by = lateral.this.sql(dialect="tsql")

            result:List[Tuple[str,str,Optional[str]]] = list()

            for argument in lateral.this.find_all(exp.Column):

                for table,column_name,_ in internal_resolve_scope_column(column=argument,\
                                                                         scope=source,\
                                                                         follow_scopes=follow_scopes,\
                                                                         ctes=ctes,\
                                                                         path=path):
                    result.append((table,column_name,derived_by))

            return result

        if not follow_scopes:
            return list()

        # For CROSS APPLY (SELECT ...) AS x

        if isinstance(lateral,exp.Lateral):

            if isinstance(lateral.this,exp.Subquery)\
                and isinstance(lateral.this.this,exp.Query):

                return internal_trace_query_column(query=lateral.this.this,\
                                                   column_name=column.name,\
                                                   ctes=ctes,\
                                                   path=path)
            return list()

        names = [name.lower() for name in lateral.named_selects]

        if column.name.lower() not in names:
            return list()

        return internal_trace_scope_index(scope=source,\
                                          index=names.index(column.name.lower()),\
                                          ctes=ctes,\
                                          path=path)

    return list()

def internal_trace_query_column(query:Expression,\
                                column_name:str,\
                                ctes:Optional[Dict[str,Expression]]=None,\
                                path:FrozenSet[Tuple[int,int]]=frozenset())->List[Tuple[str,str,Optional[str]]]:
    """
    follow the output column of a query (CTE , dervived table) back to the physical columns
    """

    scope = build_scope(query)

    if scope is None:
        return list()

    names = [name.lower() for name in query.named_selects]

    if column_name.lower() not in names:
        return list()

    return internal_trace_scope_index(scope=scope,\
                                      index=names.index(column_name.lower()),\
                                      ctes=ctes,\
                                      path=path)

def internal_trace_scope_index(scope:Scope,\
                               index:int,\
                               ctes:Optional[Dict[str,Expression]],\
                               path:FrozenSet[Tuple[int,int]])->List[Tuple[str,str,Optional[str]]]:
    """
    physical (table,column,derived_by) in index-th output column of the query of the scope
    """

    key = (id(scope.expression),index)

    if key in path:
        return list()

    path = path | {key}

    result:List[Tuple[str,str,Optional[str]]] = list()

    # for UNION / EXCEPT / INTERRSECT , we have to match the output column by their position in SELECT

    if isinstance(scope.expression,exp.SetOperation):

        for branch in scope.union_scopes:
            result.extend(internal_trace_scope_index(scope=branch,index=index,ctes=ctes,path=path))

        return result

    projections = scope.expression.expressions

    if index>=len(projections):
        return list()

    projection = projections[index]

    projection_derived_by = None

    if not internal_is_direct_column_mapping(projection):
        projection_derived_by = projection.sql(dialect="tsql")

    for column in projection.find_all(exp.Column):

        for table,column_name,derived_by in internal_resolve_scope_column(column=column,\
                                                                          scope=scope,\
                                                                          follow_scopes=True,\
                                                                          ctes=ctes,\
                                                                          path=path):
            result.append((table,
                           column_name,
                           projection_derived_by if projection_derived_by is not None else derived_by))

    return result

def internal_find_pivot_source(table_alias:str,scope:Scope)->Optional[Tuple[exp.Table,exp.Pivot]]:
    """
    find the table and its PIVOT / UNPIVOT which have alias. For example FROM table PIVOT(...) AS table_alias
    """

    for source in scope.sources.values():

        if not isinstance(source,exp.Table):
            continue

        for pivot in source.args.get("pivots") or []:

            if pivot.alias.lower()==table_alias.lower():
                return (source,pivot)

    return None

def internal_get_pivot_column(column:exp.Column,table:exp.Table,pivot:exp.Pivot)->List[Tuple[str,str,Optional[str]]]:
    """
    get the source columns of a column which in FROM table PIVOT (...) or FROM table UNPIVOT (...) 
    """

    table_name = internal_get_table_name(table)

    column_name = column.name.lower()

    # FOR year IN (...)

    for_nodes = pivot.args.get("fields") or []

    if pivot.args.get("unpivot"):

        value_names = [node.name.lower() for node in pivot.expressions]

        if column_name in value_names:

            return [
                (table_name,listed.name,None)
                for node in for_nodes
                for listed in (node.expressions or [])
                if isinstance(listed,exp.Column)
            ]

        name_names = [node.this.name.lower() for node in for_nodes if node.this is not None]

        if column_name in name_names:
            return list()

        return [(table_name,column.name,None)]

    pivoted_names = [identifier.name.lower() for identifier in pivot.args.get("columns") or []]

    if column_name in pivoted_names:

        result:List[Tuple[str,str,Optional[str]]] = list()

        for aggregate in pivot.expressions:

            derived_by = aggregate.sql(dialect="tsql")

            for source_column in aggregate.find_all(exp.Column):
                result.append((table_name,source_column.name,derived_by))

        return result

    return [(table_name,column.name,None)]

def internal_find_dml_sources(ast:Expression,target_table:str)->DmlSources:
    """
    find what the columns of UPDATE / MERGE can come from.
    """

    ctes:Dict[str,Expression] = {
        cte.alias_or_name:cte.this
        for cte in ast.find_all(exp.CTE)
    }

    # dervided table mean CTE or USING (SELECT ...) AS source , FROM (SELECT ...) AS source

    derived:Dict[str,Expression] = dict(ctes)

    for subquery in ast.find_all(exp.Subquery):

        if subquery.alias!="" and isinstance(subquery.this,exp.Query):
            derived[subquery.alias] = subquery.this

    # In UPDATE t SET ... FROM dbo.target AS t. Ignore "t" because it is the alias of the UPDATE target table (dbo.target)

    skip_ids:Set[int] = set()

    update = ast.find(exp.Update)

    if update is not None and isinstance(update.this,exp.Table):

        if internal_resolve_table_alias(statement=update,table=update.this) is not update.this:
            skip_ids.add(id(update.this))

    tables:Dict[str,str] = dict()

    for table in ast.find_all(exp.Table):

        if id(table) in skip_ids or\
            table.alias_or_name==target_table or\
            table.alias_or_name in derived:
            continue

        table_name = internal_get_table_name(table)

        if table_name!="":
            tables[table.alias_or_name] = table_name

    return DmlSources(tables=tables,derived=derived,ctes=ctes)

def internal_resolve_dml_column(column:exp.Column,sources:DmlSources)->List[Tuple[str,str,Optional[str]]]:
    """
    get physical (table,column,dervied_by) of the column of UPDATE/MERGE statement.
    Return empty if we are not sure
    """

    if column.table in sources.derived:

        traced = internal_trace_query_column(query=sources.derived[column.table],\
                                             column_name=column.name,\
                                             ctes=sources.ctes)

        return list(dict.fromkeys(traced))

    if column.table in sources.tables:
        return [(sources.tables[column.table],column.name,None)]

    return list()

def internal_is_insert_exec(ast:Expression)->bool:
    """
    check whether it is INSERT INTO target EXEC proc 
    """

    if not isinstance(ast,exp.Insert):
        return False

    select = ast.args.get("expression")

    if not isinstance(select,exp.Select) or len(select.expressions)!=1:
        return False

    projection = select.expressions[0]

    return isinstance(projection,exp.Alias) and projection.alias==INSERT_EXEC_MARKER

def find_source_target_table(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name excluding cte , List of target table name)]
    """

    #we use set because the source table can be multiple scope (such as case with CTE)

    source:Set[str] = set()

    target:List[str] = list()

    output:List[Tuple[Set[str],List[str]]] = list()
    
    if internal_is_set(ast):
        return internal_find_set_source_target(ast)
    if internal_is_declare(ast):
        return internal_find_declare_source_target(ast)
    elif internal_is_branch(ast):
        return internal_find_branch_source_target(ast)
    elif internal_is_merge(ast):
        (source,target) = internal_find_merge_source_target(ast)
    elif internal_is_try(ast):
        return internal_find_try_source_target(ast)
    elif internal_is_catch(ast):
        return internal_find_catch_source_target(ast)
    elif internal_is_contain_select(ast) and not internal_is_dml_or_ddl(ast):
        (source,target) = internal_find_select_statement_source_target(ast)
    elif internal_is_rename_table(ast):
        (source,target) = internal_find_rename_table_source_target(ast)
    elif internal_is_transaction(ast):
        return output
    # for EXEC proc / EXEC sp_executesql '...'. We should not treat procedure name as a table
    elif internal_is_execute(ast):
        return output
    elif isinstance(ast,exp.Block):
        for expression in ast.expressions:
            output.extend(find_source_target_table(ast=expression))
            
    else:

        if internal_is_insert_into(ast):


            # INSERT INTO statement source table must be find with SELECT statement source table (parse FROM and JOIN)
            (source,_) = internal_find_select_statement_source_target(ast)

            table_name = internal_find_insert_into_node_table_name(ast)

            target = [table_name]

        elif internal_is_truncate(ast):

            target = [find_base_tables(ast).pop()] 
            
        else:
            
            table_name = internal_find_update_node_table_name(ast)

            #if it not an UPDATE statement , try to find it is a DELETE statement

            if table_name is None:
                table_name = internal_find_delete_node_table_name(ast)

            if table_name is None:
                table_name = internal_find_create_table_node_table_name(ast)

            if table_name is None:
                table_name = internal_find_alter_table_node_table_name(ast)

            if table_name is not None:
                target = [table_name]
            
            if not internal_is_alter_table(ast):
                source = find_base_tables(ast,exclude=internal_find_write_only_table_nodes(ast))

            #for the CREATE TABLE statement , the parser mistake the CREATE TABLE statement as source so 
            #we got to remove it 
            if internal_is_contain_create_table(ast):
                source.remove(target[0])
            
        
    #if we do not find any target , it could be DDL or DML statement. The above work because we can still get the source table
    #because FROM , JOIN only can be parse with select statement

    if len(source)>0 or len(target)>0:
        output.append((source,target))

    return output


def has_table(ast:Expression)->bool:
    """
    Check whether the AST contain table we can parse
    """

    return internal_is_contain_select(ast) or\
          internal_is_dml_or_ddl(ast) or\
          internal_is_rename_table(ast) or\
          internal_is_merge(ast)

def internal_is_try(ast:Expression)->bool:
    """
    Check whether it start with BEGIN TRY
    """
    command_expression = ast

    if isinstance(ast,exp.Block):
        command_expression = ast.expressions[1]
    
    if not isinstance(command_expression,exp.Command):
        return False
    
    if command_expression.name!="BEGIN":
        return False
        
    expression_text = str(command_expression.expression).strip()

    return expression_text.upper().startswith("TRY")

def internal_is_catch(ast:Expression)->bool:
    """
    Check whether it is BEGIN CATCH
    """
    command_expression = ast

    if isinstance(ast,exp.Block):
        command_expression = ast.expressions[0]
    
    if not isinstance(command_expression,exp.Command):
        return False
    
    expression_text = str(command_expression.expression).strip()
    
    return bool(re.search(r'BEGIN\s+CATCH', expression_text, re.IGNORECASE))

def internal_is_declare(ast:Expression)->bool:
    """
    Check whether it is the declare statement which also set the value
    """
    command = ast.find(exp.Command)

    if command is None:
        return False
    
    if command.name.upper()!="DECLARE":
        return False
    
    expression = command.expression

    if expression is None:
        return False
    
    literal = str(expression)

    return len(split_empty_array(text=literal,sep="="))>=2


def internal_is_rename_table(ast:Expression)->bool:
    """
    Check if it contain the rename table statement
    """

    command = ast.find(exp.Command)

    if command is None:
        return False
    
    if command.name!="RENAME":
        return False
    
    expressions = command.expression

    if expressions is None:
        return False
    
    literal = expressions[0].name.lower()

    blocks = split_empty_array(text=literal,sep=" ")

    is_found_object_literal = False

    is_found_to_literal = False

    # find whether it is in RENAME OBJECT .... TO .... format

    for word in blocks:
        if word == "object":
            is_found_object_literal = True
        elif word == "to":
            is_found_to_literal = True
        
    return len(blocks)==4 and\
        is_found_object_literal\
        and is_found_to_literal

def internal_is_branch(ast:Expression)->bool:
    """
    Check if it contain the branching statement
    """
    return ast.find(exp.IfBlock) is not None or\
    ast.find(exp.WhileBlock) is not None

def internal_is_merge(ast:Expression)->bool:
    return ast.find(exp.Merge) is not None

def internal_is_set(ast:Expression)->bool:
    return ast.find(exp.Set) is not None

def split_empty_array(text:str,sep:str)->List[str]:
    """
    Split while removing the empty block
    """

    blocks = text.split(sep=sep)

    new_blocks = []

    for block in blocks:
        if block.strip()=="":
            continue

        new_blocks.append(block)


    return new_blocks

def internal_find_merge_source_target(ast:Expression)->Tuple[Set[str],List[str]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    merge = ast.find(exp.Merge)

    source:Set[str] = set()

    target:List[str] = list()

    if merge is None:
        return (source,target)
    
    target_table_node = merge.this

    if isinstance(target_table_node,exp.Table):
        target.append(internal_get_table_name(target_table_node))
    
    ctes:Dict[str,List[str]] = find_cte_dependencies(ast)

    using_node = merge.args.get("using")

    if using_node is not None:

        for table_expression in using_node.find_all(exp.Table):

            table_name = table_expression.name

            # expand the base table of cte

            if table_name in ctes:
                source = source.union(ctes[table_name])
            else:
                source.add(internal_get_table_name(table_expression))



    # make sure target table is not listed as its own source

    for table in target:
        source.discard(table)
    

    return (source,target)

def internal_find_set_source_target(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    output:List[Tuple[Set[str],List[str]]] = list()

    set_item_expression = ast.find(exp.SetItem)

    if set_item_expression is None:
        return list()
    
    for select_expression in set_item_expression.find_all(exp.Select):
        output.extend(find_source_target_table(select_expression))

    return output


def internal_find_branch_source_target(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    output:List[Tuple[Set[str],List[str]]] = list()

    if_block = ast.find(exp.IfBlock)

    while_block = ast.find(exp.WhileBlock)

    if if_block is None and\
        while_block is None:
        return list()
    
    if if_block is not None:

        if "true" in if_block.args\
            and if_block.args["true"]:

            for expression in if_block.args["true"].expressions:
                output.extend(find_source_target_table(ast=expression))

        if "false" in if_block.args\
            and if_block.args["false"]:

            for expression in if_block.args["false"].expressions:
                output.extend(find_source_target_table(ast=expression))

    elif while_block is not None:
        for expression in while_block.args["body"].expressions:
            output.extend(find_source_target_table(ast=expression))
    
    return output

def internal_find_declare_source_target(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    output:List[Tuple[Set[str],List[str]]] = list()

    if not internal_is_declare(ast):
        return list()
    
    command = ast.find(exp.Command)

    expression = command.expression

    literal = str(expression)

    blocks = split_empty_array(text=literal,sep="=")

    declare_body = "".join(blocks[1:])

    inner_asts = parse(declare_body,dialect="tsql")
            
    for inner_ast in find_parseable_ast(asts=inner_asts):
        output.extend(find_source_target_table(inner_ast))
    
    return output

def internal_find_try_source_target(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    output:List[Tuple[Set[str],List[str]]] = list()
    
    if not isinstance(ast,exp.Command):
        return list()

    expression_text = str(ast.expression)

    # remove TRY prefix and whitespace and new line

    try_body = re.sub(r'^\s*TRY\s*\n?',\
                      '',\
                    expression_text,\
                    flags=re.IGNORECASE).strip()

    if try_body:
        try:
            inner_asts = parse(try_body,dialect="tsql")
            
            for inner_ast in find_parseable_ast(asts=inner_asts):
                output.extend(find_source_target_table(inner_ast))
        except Exception:
            pass

    
    return output

def internal_find_catch_source_target(ast:Expression)->List[Tuple[Set[str],List[str]]]:
    """
    List[(Set of source table name, List of target table name)]
    """
    output:List[Tuple[Set[str],List[str]]] = list()

    if not isinstance(ast,exp.Command):
        return list()

    expression_text = str(ast.expression)

    parts = re.split(r'BEGIN\s+CATCH\s*\n?',\
                     expression_text,\
                    flags=re.IGNORECASE)

    if len(parts)<2:
        return output

    catch_body = parts[-1].strip()

    # there is weird single quote at end 

    catch_body = catch_body.removesuffix("'")

    if catch_body:

        try:
            inner_asts = parse(catch_body,dialect="tsql")
            
            for inner_ast in find_parseable_ast(asts=inner_asts):
                output.extend(find_source_target_table(inner_ast))
        except Exception:
            pass

    return output

def internal_find_rename_table_source_target(ast:Expression)->Tuple[Set[str],List[str]]:
    """
    (Set of source table name, List of target table name)
    """

    source:Set[str] = set()

    target:List[str] = list()

    command = ast.find(exp.Command)

    if command.name == "RENAME":

        expression = command.expression

        literal = expression[0].name

        blocks = split_empty_array(text=literal.strip(),sep=" ")

        removed_blocks = []

        for block in blocks:
        
            lower = block.lower()

            if lower=="object" or lower=="to":
                continue

            removed_blocks.append(block)

        
        source_table = removed_blocks[0]

        target_block = removed_blocks[1]

        source_dot_blocks = source_table.split(".")

        source_prefix = ""


        for index in range(len(source_dot_blocks)-1):
            source_prefix+=f"{source_dot_blocks[index]}."

        target_table = source_prefix+target_block

        source.add(source_table)
        target.append(target_table)

    return (source,target)

def internal_find_select_statement_source_target(ast:Expression)->Tuple[Set[str],List[str]]:
    """
    (Set of source table name excluding cte , List of target table name)
    """

    source:Set[str] = set()

    target:List[str] = list()

    for cte_ast in ast.find_all(exp.CTE):

        for base_table in find_base_tables(ast=cte_ast):

            source.add(base_table)

    root = build_scope(ast)

    if root is None:
        return (source,target)

    for scope in root.traverse():
        
        cte_names = [cte.alias for cte in scope.ctes]

        all_physical_tables = [internal_get_table_name(table) for table in scope.tables if table.name not in cte_names]
        
        #table which is found in FROM or JOIN statement

        from_join_tables = [

            internal_get_table_name(source) for alias,(node,source) in scope.selected_sources.items() 
            #table valued function (OPENQUERY(...)) has no physical table name
            if isinstance(source,exp.Table) and internal_get_table_name(source)

        ]

        source.update(from_join_tables)

        #try to get the target only if the target have not been found in previous scope

        if len(target)==0:
            target = [table for table in all_physical_tables if table not in source and table]

    return (source,target) 

def internal_is_contain_select(ast:Expression)->bool:
    """
    Check if it contain the select statement
    """
    return ast.find(exp.Select) is not None

def internal_is_contain_create_table(ast:Expression)->bool:
    """
    Check whether it contains the create table statement
    """
    return ast.find(exp.Create) is not None 

def internal_find_insert_into_node_table_name(ast:Expression)->Optional[str]:
    """
    Find the target table name we INSERT INTO
    """
    node = ast.find(exp.Insert)

    #if it is a INSERT INTO statement

    if node is None:
        return None 
    
    table = node.this.find(exp.Table)

    #put the INSERT INTO table name as the target
    return internal_get_table_name(table)

def internal_find_update_node_table_name(ast:Expression)->Optional[str]:
    """
    Find the table that we UPDATE to
    """
    node = ast.find(exp.Update)

    #if it is a Update statement

    if node is None:
        return None 
    
    table = node.this.find(exp.Table)

    # replace alias with real base table name in UPDATE t SET ... FROM dbo.target AS t
    table = internal_resolve_table_alias(statement=node,table=table)

    #put the UPDATE table name as the target
    return internal_get_table_name(table)

def internal_find_delete_node_table_name(ast:Expression)->Optional[str]:
    """
    Find the table that we DELETE from
    """
    node = ast.find(exp.Delete)

    #if it is a DELETE statement

    if node is None:
        return None 
    
    table = node.this.find(exp.Table)

    #put the DELETE table name as the target
    return internal_get_table_name(table)

def internal_find_create_table_node_table_name(ast:Expression)->Optional[str]:
    """
    Find the table that we CREATE TABLE from
    """
    node = ast.find(exp.Create)

    #if it is a  CREATE TABLE statement

    if node is None:
        return None 


    table = node.find(exp.Table)

    #put the CREATE TABLE table name as the target
    return internal_get_table_name(table)

def internal_find_alter_table_node_table_name(ast:Expression)->Optional[str]:
    """
    Find the table that we ALTER TABLE
    """
    if not internal_is_alter_table(ast):
        return None

    table = ast.find(exp.Alter).find(exp.Table)

    if table is None:
        return None

    return internal_get_table_name(table)

def internal_is_alter_table(ast:Expression)->bool:
    """
    Check whether it contains the ALTER TABLE statement (not ALTER VIEW , ALTER INDEX,...)
    """
    node = ast.find(exp.Alter)

    if node is None:
        return False

    return str(node.args.get("kind") or "").upper()=="TABLE"

def internal_is_execute(ast:Expression)->bool:
    """
    Check whether it is the EXEC statement (EXEC proc , EXEC sp_executesql ,...)
    """
    return isinstance(ast,exp.Execute)

def internal_find_write_only_table_nodes(ast:Expression)->List[Expression]:

    nodes:List[Expression] = list()

    update = ast.find(exp.Update)

    if update is not None and isinstance(update.this,exp.Table):
        nodes.append(update.this)

    delete = ast.find(exp.Delete)

    if delete is not None:
        nodes.extend(delete.args.get("tables") or [])

    return nodes

def internal_resolve_table_alias(statement:Expression,table:exp.Table)->exp.Table:
    """
    If table is only an alias. For example UPDATE t SET ... FROM dbo.target AS t , return the table node it refers to, otherwise return 
    the table itself
    """
    #database.schema.table can not be an alias
    if table.args.get("db") is not None or table.args.get("catalog") is not None:
        return table

    for candidate in statement.find_all(exp.Table):

        #T-SQL identifier is case insensitive by default
        if candidate is not table and candidate.alias.lower()==table.name.lower():
            return candidate

    return table

def internal_is_dml_or_ddl(ast:Expression)->bool:
    return ast.find(exp.Insert) is not None\
    or ast.find(exp.Update) is not None\
    or ast.find(exp.Delete) is not None\
    or ast.find(exp.Create) is not None\
    or ast.find(exp.Drop) is not None\
    or internal_is_alter_table(ast)


def internal_is_insert_into(ast:Expression)->bool:
    return ast.find(exp.Insert) is not None

def internal_is_transaction(ast:Expression)->bool:
    return isinstance(ast,(exp.Transaction,exp.Commit,exp.Rollback))

def internal_is_truncate(ast:Expression)->bool:
    return ast.find(exp.TruncateTable) is not None

def find_parseable_ast(asts:List[Expression])->List[Expression]:
    """
    Get the ast we can parse. 
    Ignore statement with non table related statement
    Return list[AST]
    """

    parseable_ast:List[Expression] = list()

    for ast in asts:

        if ast is None:
            continue
        
        # we still need to get try body

        if internal_is_try(ast):
            parseable_ast.append(ast)
            continue
        
        # we need to get catch body
        
        if internal_is_catch(ast):
            parseable_ast.append(ast)
            continue

        if internal_is_set(ast):
            parseable_ast.append(ast)
            continue

        if internal_is_declare(ast):
            parseable_ast.append(ast)
            continue
        
        if internal_is_truncate(ast):
            parseable_ast.append(ast)
            continue

        # skip if it the transaction marker

        if internal_is_transaction(ast):
            continue

        if has_table(ast):
            parseable_ast.append(ast)
            continue

        if isinstance(ast,exp.Command):
            continue

    return parseable_ast


def internal_get_table_name(table_expression:Expression)->str:
    """
    From the table_expression , try to get the table name in 
    database.schema.table format
    """

    database_name = None

    schema_name = None

    table_name = internal_get_table_part_name(table_expression)

    if "db" in table_expression.args.keys() and table_expression.args["db"] is not None:
        schema_name = table_expression.args["db"].name

    if "catalog" in table_expression.args.keys() and table_expression.args["catalog"] is not None:
        database_name = table_expression.args["catalog"].name

    return internal_add_surfix(database_name,".","") + internal_add_surfix(schema_name,".","") + table_name

def internal_get_table_part_name(table_expression:Expression)->str:
    """
    get the table name (without database and schema) usint TSQL notation
    """
    part = table_expression.args.get("this")

    if isinstance(part,exp.Anonymous):

        # for OPENROWSET(BULK 'path',...) , extract the file name as source
        if part.name.upper()=="OPENROWSET_BULK" and\
            len(part.expressions)>0 and\
            isinstance(part.expressions[0],exp.Literal):
            return part.expressions[0].name

        return ""

    if isinstance(part,exp.Parameter):
        return "@"+part.name

    if isinstance(part,exp.Identifier):

        if part.args.get("global_"):
            return "##"+part.name

        if part.args.get("temporary"):
            return "#"+part.name

    return table_expression.name

def internal_add_surfix(text:str,surfix:str,false_value:str)->str:
    if text is None:
        return false_value
    
    return text+surfix