from unittest.mock import MagicMock, patch

import pytest

from hsclient.hydroshare import HydroShare, Resource

S3_BASE = "test-bucket/abc123/data/contents"


class _Target:
    """One way of calling read_file(): on HydroShare with a full S3 path, or on Resource with a path relative to
    the resource's contents root. Both must resolve to the same S3 path and behave the same."""

    def __init__(self, name, obj, s3_client):
        self.name = name
        self.obj = obj
        self.s3_client = s3_client

    def read_file(self, relative_path, *args, **kwargs):
        return self.call("read_file", relative_path, *args, **kwargs)

    def call(self, method_name, relative_path, *args, **kwargs):
        """Calls any read method (read_file, read_csv, ...) with the path form this class expects."""
        path = f"{S3_BASE}/{relative_path}" if self.name == "hydroshare" else relative_path
        return getattr(self.obj, method_name)(path, *args, **kwargs)


def _hydroshare_with_s3(mock_s3_client):
    hs = HydroShare()  # no username/password -> no network calls, s3_client is None
    hs._s3_client = mock_s3_client
    return hs


def _resource_with_s3(mock_s3_client):
    resource = Resource(
        map_path="/resource/abc123/data/resourcemap.xml",
        hs_session=MagicMock(),
        s3_client_provider=lambda: mock_s3_client,
    )
    resource._parsed_s3_bucket_path = S3_BASE
    return resource


@pytest.fixture(params=["hydroshare", "resource"])
def target(request):
    """read_file() on HydroShare and on Resource, each with a mocked s3fs S3FileSystem (no network)."""
    mock_s3_client = MagicMock()
    factory = _hydroshare_with_s3 if request.param == "hydroshare" else _resource_with_s3
    return _Target(request.param, factory(mock_s3_client), mock_s3_client)


# --- S3 client availability ---


def test_hydroshare_read_file_raises_without_s3_client():
    hs = HydroShare()
    assert hs.s3_client is None
    with pytest.raises(Exception, match="S3 client is not available"):
        hs.read_file(f"{S3_BASE}/my_data.zarr")


def test_resource_read_file_raises_without_s3_client():
    resource = Resource(map_path="/resource/abc123/data/resourcemap.xml", hs_session=MagicMock(), s3_client=None)
    resource._parsed_s3_bucket_path = S3_BASE
    with pytest.raises(Exception, match="S3 client is not available"):
        resource.read_file("my_data.zarr")


def test_read_file_lazily_creates_s3_client_for_signed_in_user():
    """read_file must go through the lazy s3_client property, so a signed-in user whose S3 client has not been
    created yet still gets one."""
    mock_s3_client = MagicMock()
    with patch("hsclient.hydroshare.HydroShareSession.get") as mock_get:
        with patch("hsclient.hydroshare.HydroShareSession.post") as mock_post:
            with patch("hsclient.hydroshare.s3fs") as mock_s3fs:
                with patch("hsclient.hydroshare.xarray") as mock_xarray:
                    mock_get.return_value = MagicMock(status_code=200, json=lambda: {"username": "test_user"})
                    mock_post.return_value = MagicMock(
                        status_code=201, json=lambda: {"access_key": "AKIATEST", "secret_key": "SECRETTEST"}
                    )
                    mock_s3fs.S3FileSystem.return_value = mock_s3_client

                    hs = HydroShare(username="test_user", password="test_pass")
                    assert hs._s3_client is None  # not created at sign-in

                    result = hs.read_file(f"{S3_BASE}/my_data.zarr")

    mock_s3fs.S3FileSystem.assert_called_once()
    mock_s3_client.get_mapper.assert_called_once_with(f"{S3_BASE}/my_data.zarr")
    assert result is mock_xarray.open_zarr.return_value


# --- Resource path resolution ---


@pytest.mark.parametrize(
    "relative_path",
    ["data.csv", "my_folder/data.csv", "/my_folder/data.csv", "my_folder/data.csv/"],
)
def test_resource_read_file_resolves_path_relative_to_contents_root(relative_path):
    mock_s3_client = MagicMock()
    resource = _resource_with_s3(mock_s3_client)
    with patch("hsclient.hydroshare.pandas"):
        resource.read_file(relative_path)

    expected = f"{S3_BASE}/{relative_path.strip('/')}"
    mock_s3_client.open.assert_called_once_with(expected)


def test_resource_read_file_accepts_paths_from_s3_list_objects():
    """A path returned by s3_list_objects() can be passed straight to read_file()."""
    mock_s3_client = MagicMock()
    mock_s3_client.find.return_value = [f"{S3_BASE}/my_folder/data.csv"]
    resource = _resource_with_s3(mock_s3_client)

    listed = resource.s3_list_objects(recursive=True, include_folders=False)
    assert listed == ["my_folder/data.csv"]

    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        result = resource.read_file(listed[0])

    mock_s3_client.open.assert_called_once_with(f"{S3_BASE}/my_folder/data.csv")
    assert result is mock_pandas.read_csv.return_value


# --- Format detection and object_type handling (same on both classes) ---


def test_read_file_unsupported_extension_raises(target):
    with pytest.raises(ValueError, match="Unsupported file format '.txt'"):
        target.read_file("notes.txt")


def test_read_file_invalid_object_type_pair_raises(target):
    """A parquet file cannot be loaded as an xarray object."""
    with pytest.raises(ValueError, match="Cannot load a '.parquet' file as 'xarray'"):
        target.read_file("table.parquet", object_type="xarray")


def test_read_file_deferred_format_raises_not_implemented(target):
    """Multi-file / non-seekable formats are registered but cannot be read yet."""
    for path in ("layer.shp", "series.sqlite"):
        with pytest.raises(NotImplementedError, match="Reading '.+' files is not supported yet"):
            target.read_file(path)


def test_read_file_deferred_format_validates_object_type_first(target):
    """An invalid object_type on a deferred format still fails validation before the guard."""
    with pytest.raises(ValueError, match="Cannot load a '.sqlite' file as 'xarray'"):
        target.read_file("series.sqlite", object_type="xarray")


def test_read_file_zarr_dispatches_to_open_zarr(target):
    store = object()
    target.s3_client.get_mapper.return_value = store
    with patch("hsclient.hydroshare.xarray") as mock_xarray:
        result = target.read_file("my_data.zarr")

    target.s3_client.get_mapper.assert_called_once_with(f"{S3_BASE}/my_data.zarr")
    mock_xarray.open_zarr.assert_called_once_with(store)
    assert result is mock_xarray.open_zarr.return_value


def test_read_file_zarr_trailing_slash(target):
    with patch("hsclient.hydroshare.xarray") as mock_xarray:
        result = target.read_file("my_data.zarr/")

    assert target.s3_client.get_mapper.call_count == 1
    assert result is mock_xarray.open_zarr.return_value


def test_read_file_csv_dispatches_to_read_csv(target):
    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        result = target.read_file("data.csv")

    target.s3_client.open.assert_called_once_with(f"{S3_BASE}/data.csv")
    assert mock_pandas.read_csv.call_count == 1
    assert result is mock_pandas.read_csv.return_value


def test_read_file_forwards_reader_kwargs(target):
    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        target.read_file("data.csv", sep=";", nrows=10)

    _, kwargs = mock_pandas.read_csv.call_args
    assert kwargs == {"sep": ";", "nrows": 10}


def test_read_file_parquet_defaults_to_pandas(target):
    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        result = target.read_file("table.parquet")

    assert mock_pandas.read_parquet.call_count == 1
    assert result is mock_pandas.read_parquet.return_value


def test_read_file_parquet_as_pyarrow(target):
    with patch("hsclient.hydroshare.pyarrow_parquet") as mock_pq:
        result = target.read_file("table.parquet", object_type="pyarrow")

    assert mock_pq.read_table.call_count == 1
    assert result is mock_pq.read_table.return_value


def test_read_file_netcdf_uses_h5netcdf_engine(target):
    with patch("hsclient.hydroshare.xarray") as mock_xarray:
        target.read_file("data.nc")

    _, kwargs = mock_xarray.open_dataset.call_args
    assert kwargs.get("engine") == "h5netcdf"


def test_read_file_tif_dispatches_to_rasterio(target):
    with patch("hsclient.hydroshare.rasterio") as mock_rasterio:
        result = target.read_file("dem.tif")

    assert mock_rasterio.open.call_count == 1
    assert result is mock_rasterio.open.return_value


def test_read_file_vrt_dispatches_to_rasterio(target):
    """A .vrt is the main file of a GeoRaster aggregation; rasterio/GDAL opens it, resolving the
    referenced source rasters through the s3fs opener."""
    with patch("hsclient.hydroshare.rasterio") as mock_rasterio:
        result = target.read_file("mosaic.vrt")

    mock_rasterio.open.assert_called_once_with(f"{S3_BASE}/mosaic.vrt", opener=target.s3_client)
    assert result is mock_rasterio.open.return_value


def test_read_file_missing_dependency_raises(target):
    with patch("hsclient.hydroshare.xarray", None):
        with pytest.raises(Exception, match="xarray package was not found"):
            target.read_file("my_data.zarr")


# --- Format-specific methods: read_zarr, read_netcdf, read_csv, read_parquet, read_raster ---

# method name -> (a file it reads, the module-level dependency to patch, the library function it must call)
FORMAT_METHODS = {
    "read_zarr": ("my_data.zarr", "xarray", "open_zarr"),
    "read_netcdf": ("data.nc", "xarray", "open_dataset"),
    "read_csv": ("data.csv", "pandas", "read_csv"),
    "read_parquet": ("table.parquet", "pandas", "read_parquet"),
    "read_raster": ("dem.tif", "rasterio", "open"),
}


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_format_method_dispatches_to_library_reader(target, method_name):
    file_name, module_name, func_name = FORMAT_METHODS[method_name]
    with patch(f"hsclient.hydroshare.{module_name}") as mock_module:
        result = target.call(method_name, file_name)

    library_func = getattr(mock_module, func_name)
    assert library_func.call_count == 1
    assert result is library_func.return_value


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_format_method_resolves_s3_path(target, method_name):
    """Both classes resolve to the same full S3 path: the s3fs call gets bucket/prefix/<relative path>."""
    file_name, module_name, _ = FORMAT_METHODS[method_name]
    with patch(f"hsclient.hydroshare.{module_name}") as mock_module:
        target.call(method_name, f"my_folder/{file_name}")

    expected = f"{S3_BASE}/my_folder/{file_name}"
    if method_name == "read_zarr":
        target.s3_client.get_mapper.assert_called_once_with(expected)
    elif method_name == "read_raster":
        mock_module.open.assert_called_once_with(expected, opener=target.s3_client)
    else:
        target.s3_client.open.assert_called_once_with(expected)


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_format_method_forwards_reader_kwargs(target, method_name):
    file_name, module_name, func_name = FORMAT_METHODS[method_name]
    with patch(f"hsclient.hydroshare.{module_name}") as mock_module:
        target.call(method_name, file_name, some_option=1, other_option="x")

    _, kwargs = getattr(mock_module, func_name).call_args
    assert kwargs["some_option"] == 1
    assert kwargs["other_option"] == "x"


def test_read_netcdf_uses_h5netcdf_engine(target):
    with patch("hsclient.hydroshare.xarray") as mock_xarray:
        target.call("read_netcdf", "data.nc")

    _, kwargs = mock_xarray.open_dataset.call_args
    assert kwargs.get("engine") == "h5netcdf"


def test_read_zarr_trailing_slash(target):
    with patch("hsclient.hydroshare.xarray") as mock_xarray:
        result = target.call("read_zarr", "my_data.zarr/")

    assert target.s3_client.get_mapper.call_count == 1
    assert result is mock_xarray.open_zarr.return_value


@pytest.mark.parametrize("file_name", ["dem.tif", "dem.tiff", "mosaic.vrt", "DEM.TIF"])
def test_read_raster_covers_all_raster_extensions(target, file_name):
    with patch("hsclient.hydroshare.rasterio") as mock_rasterio:
        result = target.call("read_raster", file_name)

    mock_rasterio.open.assert_called_once_with(f"{S3_BASE}/{file_name}", opener=target.s3_client)
    assert result is mock_rasterio.open.return_value


@pytest.mark.parametrize("object_type", [None, "pandas"])
def test_read_parquet_defaults_to_pandas(target, object_type):
    args = () if object_type is None else (object_type,)
    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        result = target.call("read_parquet", "table.parquet", *args)

    assert mock_pandas.read_parquet.call_count == 1
    assert result is mock_pandas.read_parquet.return_value


def test_read_parquet_as_pyarrow(target):
    with patch("hsclient.hydroshare.pyarrow_parquet") as mock_pq:
        with patch("hsclient.hydroshare.pandas") as mock_pandas:
            result = target.call("read_parquet", "table.parquet", object_type="pyarrow")

    assert mock_pq.read_table.call_count == 1
    assert mock_pandas.read_parquet.call_count == 0
    assert result is mock_pq.read_table.return_value


def test_read_parquet_invalid_object_type_raises(target):
    with pytest.raises(ValueError, match="Cannot load a '.parquet' file as 'xarray'"):
        target.call("read_parquet", "table.parquet", object_type="xarray")


@pytest.mark.parametrize(
    "method_name, file_name, expected_exts",
    [
        ("read_zarr", "data.nc", ".zarr"),
        ("read_netcdf", "my_data.zarr", ".nc"),
        ("read_csv", "table.parquet", ".csv"),
        ("read_parquet", "data.csv", ".parquet"),
        ("read_raster", "data.csv", ".tif, .tiff, .vrt"),
        ("read_csv", "series.sqlite", ".csv"),  # registered-but-unreadable formats are rejected the same way
        ("read_raster", "layer.shp", ".tif, .tiff, .vrt"),
    ],
)
def test_format_method_rejects_other_known_extension(target, method_name, file_name, expected_exts):
    """A file whose extension belongs to a different reader is rejected before any library or S3 call, naming the
    method and the extensions it reads."""
    ext = "." + file_name.rsplit(".", 1)[1]
    with pytest.raises(ValueError, match=rf"{method_name}\(\) reads {expected_exts} files, but got a '{ext}' file"):
        target.call(method_name, file_name)

    target.s3_client.open.assert_not_called()
    target.s3_client.get_mapper.assert_not_called()


@pytest.mark.parametrize(
    "file_name, suggests_read_file", [("table.parquet", True), ("layer.shp", False), ("series.sqlite", False)]
)
def test_format_method_mismatch_suggests_read_file_only_when_it_can_read(target, file_name, suggests_read_file):
    """Pointing to read_file() is only helpful for a format read_file() can actually read."""
    with pytest.raises(ValueError) as excinfo:
        target.call("read_csv", file_name)

    assert ("Use read_file()" in str(excinfo.value)) is suggests_read_file


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
@pytest.mark.parametrize("file_name", ["notes.txt", "no_extension"])
def test_format_method_rejects_unsupported_extension(target, method_name, file_name):
    """An extension no reader handles gives the same error as read_file()."""
    with pytest.raises(ValueError, match="Unsupported file format"):
        target.call(method_name, file_name)


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_format_method_missing_dependency_raises(target, method_name):
    file_name, module_name, _ = FORMAT_METHODS[method_name]
    with patch(f"hsclient.hydroshare.{module_name}", None):
        with pytest.raises(Exception, match=f"{module_name} package was not found"):
            target.call(method_name, file_name)


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_hydroshare_format_method_raises_without_s3_client(method_name):
    hs = HydroShare()
    assert hs.s3_client is None
    file_name = FORMAT_METHODS[method_name][0]
    with pytest.raises(Exception, match="S3 client is not available"):
        getattr(hs, method_name)(f"{S3_BASE}/{file_name}")


@pytest.mark.parametrize("method_name", sorted(FORMAT_METHODS))
def test_resource_format_method_raises_without_s3_client(method_name):
    resource = Resource(map_path="/resource/abc123/data/resourcemap.xml", hs_session=MagicMock(), s3_client=None)
    resource._parsed_s3_bucket_path = S3_BASE
    with pytest.raises(Exception, match="S3 client is not available"):
        getattr(resource, method_name)(FORMAT_METHODS[method_name][0])


def test_resource_format_method_accepts_paths_from_s3_list_objects():
    mock_s3_client = MagicMock()
    mock_s3_client.find.return_value = [f"{S3_BASE}/my_folder/data.csv"]
    resource = _resource_with_s3(mock_s3_client)

    listed = resource.s3_list_objects(recursive=True, include_folders=False)
    with patch("hsclient.hydroshare.pandas") as mock_pandas:
        result = resource.read_csv(listed[0])

    mock_s3_client.open.assert_called_once_with(f"{S3_BASE}/my_folder/data.csv")
    assert result is mock_pandas.read_csv.return_value


# --- Integration ---


@pytest.mark.integration
def test_read_file_zarr_to_xarray_integration(hydroshare, new_resource, tmp_path):
    """
    End-to-end: write a small zarr store to a resource's S3 location, then read it back into an xarray.Dataset
    through read_file() and read_zarr() on both HydroShare and Resource. Requires a HydroShare/S3 backend and
    xarray+zarr.
    """
    xarray = pytest.importorskip("xarray")
    pytest.importorskip("zarr")
    import numpy as np

    assert hydroshare.s3_client is not None, "S3 client required for this integration test"

    ds = xarray.Dataset(
        {"temperature": ("time", np.arange(5, dtype="float64"))},
        coords={"time": np.arange(5)},
    )
    zarr_s3_path = f"{new_resource.s3_path}/sample.zarr"
    # Write locally and upload file-by-file.
    local_zarr = tmp_path / "sample.zarr"
    ds.to_zarr(str(local_zarr), mode="w")
    for local_file in local_zarr.rglob("*"):
        if local_file.is_file():
            relative_path = local_file.relative_to(local_zarr).as_posix()
            hydroshare.s3_client.put_file(str(local_file), f"{zarr_s3_path}/{relative_path}")

    for loaded in (
        hydroshare.read_file(zarr_s3_path),
        new_resource.read_file("sample.zarr"),
        hydroshare.read_zarr(zarr_s3_path),
        new_resource.read_zarr("sample.zarr"),
    ):
        assert loaded.__class__.__name__ == "Dataset"
        assert int(loaded.sizes["time"]) == 5
