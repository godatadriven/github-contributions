import { useMemo, useState } from 'react';
import { useDuckDbQuery } from 'duckdb-wasm-kit';

function useQuery<T>(query: string) {
    const { arrow, loading, error } = useDuckDbQuery(query);
    const [lastArrow, setLastArrow] = useState(arrow);

    if (!loading && arrow && arrow !== lastArrow) {
        setLastArrow(arrow);
    }

    const activeArrow = !loading && arrow ? arrow : lastArrow;
    const data = useMemo<T[] | undefined>(() => {
        if (activeArrow) {
            return activeArrow.toArray().map((record: { toJSON: () => T; }) => record.toJSON());
        }
        return undefined;
    }, [activeArrow]);

    return { data, loading, error };
}

export default useQuery;