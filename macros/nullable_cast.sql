{% macro nullable_cast(column, type) -%}
    cast(nullif(cast({{ column }} as varchar), '') as {{ type }})
{%- endmacro %}
