import { FormControl, InputLabel, MenuItem, Select, SelectChangeEvent } from '@mui/material';

interface SelectBoxProps {
    items: string[];
    label: string;
    value: string;
    onChangeValue: (value: string) => void;
}

function SelectBox({
    items,
    label,
    value,
    onChangeValue,
}: SelectBoxProps) {
    function onChange(event: SelectChangeEvent) {
        onChangeValue(event.target.value);
    }
    
    const idPrefix = label.toLowerCase().replace(/\s+/g, '-');

    return (
        <FormControl fullWidth>
            <InputLabel id={`${idPrefix}-select-label`}>{label}</InputLabel>
            <Select
                labelId={`${idPrefix}-select-label`}
                id={`${idPrefix}-select`}
                value={value}
                label={label}
                onChange={onChange}
            >
                {items.map(item => (
                    <MenuItem value={item} key={`${item}`}>{item}</MenuItem>
                ))}
            </Select>
        </FormControl>
    );
}

export default SelectBox;